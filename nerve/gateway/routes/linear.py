"""Admin setup and the two public entry points for the Linear channel."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from nerve.channels.linear import MAX_WEBHOOK_BYTES, LinearChannel, LinearConflict, LinearWebhookError
from nerve.channels.linear_api import (
    LINEAR_AGENT_EVENTS,
    LINEAR_CALLBACK_PATH,
    LINEAR_WEBHOOK_PATH,
    LinearAPIError,
    public_https_origin,
)
from nerve.config import get_config
from nerve.gateway.routes._deps import get_deps
from nerve.gateway.routes.accounts import require_account, setup_required
from nerve.identity import Actor

router = APIRouter(prefix="/api/setup/channels/linear")
public_router = APIRouter()


def _channel() -> LinearChannel:
    channel = get_deps().linear_channel
    if not channel or not channel.available:
        raise HTTPException(status_code=404, detail="Linear is unavailable on this instance.")
    return channel


async def _admin(actor: Actor = Depends(require_account)) -> tuple[LinearChannel, Actor]:
    channel = _channel()
    if setup_required(await channel.db.login_state(), get_config()):
        raise HTTPException(status_code=409, detail="Claim this Nerve instance before connecting Linear.")
    # As with local account administration, a signed-in local person can
    # manage the instance. The agent's system and MCP tokens cannot.
    return channel, actor


class LinearAppInput(BaseModel):
    public_origin: str = Field(max_length=512)
    client_id: str = Field(max_length=256)
    client_secret: str = Field("", max_length=512)
    webhook_secret: str = Field("", max_length=512)


class LinearWorkspaceInput(BaseModel):
    generation: UUID


class LinearMemberInput(LinearWorkspaceInput):
    enabled: bool


async def _status(channel: LinearChannel) -> dict:
    app = await channel.db.get_linear_app()
    grant = await channel.db.get_linear_installation()
    return {
        "public_origin": app.public_origin if app else "",
        "client_id": app.client_id if app else "",
        "client_secret_saved": bool(app and app.client_secret),
        "webhook_secret_saved": bool(app and app.webhook_secret),
        "oauth_callback_path": LINEAR_CALLBACK_PATH,
        "webhook_path": LINEAR_WEBHOOK_PATH,
        "webhook_events": LINEAR_AGENT_EVENTS,
        "workspace": {
            "name": grant.workspace_name,
            "generation": grant.generation,
            "needs_reauthorization": bool(grant.needs_reauthorization),
            "last_webhook_at": (
                datetime.fromtimestamp(grant.last_webhook_at, UTC).isoformat() if grant.last_webhook_at else None
            ),
        } if grant else None,
    }


@router.get("")
async def get_linear_status(admin: tuple[LinearChannel, Actor] = Depends(_admin)):
    return await _status(admin[0])


@router.put("/app")
async def put_linear_app(req: LinearAppInput, admin: tuple[LinearChannel, Actor] = Depends(_admin)):
    channel, _ = admin
    try:
        origin = public_https_origin(req.public_origin)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    client_id, client_secret, webhook_secret = (
        req.client_id.strip(), req.client_secret.strip(), req.webhook_secret.strip(),
    )
    if not client_id or any(not ("!" <= char <= "~") for char in client_id + client_secret + webhook_secret):
        raise HTTPException(status_code=400, detail="Enter a Client ID and use single-line Linear credentials.")
    try:
        await channel.save_app(origin, client_id, client_secret, webhook_secret)
    except LinearConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return await _status(channel)


@router.post("/authorize")
async def start_linear_authorization(admin: tuple[LinearChannel, Actor] = Depends(_admin)):
    channel, actor = admin
    try:
        attempt, url = await channel.begin_authorization(actor.actor_id)
    except LinearConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"attempt": attempt, "url": url}


@router.get("/authorize/{attempt}")
async def linear_authorization_status(attempt: str, admin: tuple[LinearChannel, Actor] = Depends(_admin)):
    channel, actor = admin
    return channel.authorization_status(actor.actor_id, attempt)


@router.delete("/authorize/{attempt}")
async def cancel_linear_authorization(attempt: str, admin: tuple[LinearChannel, Actor] = Depends(_admin)):
    channel, actor = admin
    return await channel.cancel_authorization(actor.actor_id, attempt)


@router.post("/disconnect")
async def disconnect_linear(req: LinearWorkspaceInput, admin: tuple[LinearChannel, Actor] = Depends(_admin)):
    channel, _ = admin
    try:
        revoked = await channel.disconnect(str(req.generation))
    except LinearConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"revoked": revoked}


@router.get("/members")
async def linear_members(generation: UUID, admin: tuple[LinearChannel, Actor] = Depends(_admin)):
    try:
        return await admin[0].members(str(generation))
    except LinearConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except LinearAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.put("/members/{user_id}")
async def set_linear_member(
    user_id: UUID, req: LinearMemberInput, admin: tuple[LinearChannel, Actor] = Depends(_admin),
):
    try:
        await admin[0].set_member(str(req.generation), str(user_id), req.enabled)
    except LinearConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except LinearAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return {"enabled": req.enabled}


@public_router.get(LINEAR_CALLBACK_PATH, include_in_schema=False)
async def linear_oauth_callback(request: Request):
    channel = _channel()
    state = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    if len(state) > 128 or len(code) > 2048:
        raise HTTPException(status_code=400, detail="Invalid Linear authorization.")
    result = await channel.finish_authorization(state, code, denied="error" in request.query_params)
    ok = result == "succeeded"
    return PlainTextResponse(
        "Linear is connected. Return to the Nerve setup tab." if ok
        else "Linear authorization did not complete. Return to the Nerve setup tab.",
        status_code=200 if ok else 400,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@public_router.post(LINEAR_WEBHOOK_PATH, include_in_schema=False)
async def linear_webhook(request: Request):
    channel = _channel()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Linear webhook is too large.")
        body.extend(chunk)
    try:
        await channel.receive(
            bytes(body), request.headers.get("Linear-Signature", ""), request.headers.get("Linear-Delivery", ""),
        )
    except LinearWebhookError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    return Response(status_code=200)
