"""Native Linear flow with real routes, SQLite, and the Nerve channel router."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from nerve.agent.sessions import SessionManager
from nerve.channels.linear import LinearChannel
from nerve.channels.linear_api import LINEAR_SCOPES, LinearAPI
from nerve.channels.router import ChannelRouter
from nerve.gateway.routes import _deps
from nerve.gateway.routes import linear as routes

APP = "https://nerve.example.test"
CLIENT_ID = "linear-app-id"
CLIENT_SECRET = "client-secret-for-test"
WEBHOOK_SECRET = "webhook-secret-for-test"
WORKSPACE_ID = str(uuid4())
APP_USER = str(uuid4())
MEMBER = str(uuid4())
LINEAR_SESSION = str(uuid4())
ISSUE = str(uuid4())
SETUP = "/api/setup/channels/linear"


class Turns:
    def __init__(self, db):
        self.sessions = SessionManager(db)
        self.calls = []
        self.tasks = {}
        self.stop = []

    async def run(self, *, session_id, user_message, **kwargs):
        self.calls.append((session_id, user_message))
        if user_message == "Wait for Stop":
            await asyncio.Event().wait()
        return f"Answer: {user_message}"

    def register_task(self, session_id, task):
        self.tasks[session_id] = task

    async def stop_turn(self, session_id, **kwargs):
        self.stop.append(session_id)
        task = self.tasks[session_id]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return {"turn": "stopped"}


class LinearUpstream:
    def __init__(self):
        self.token_requests = []
        self.revocations = []
        self.activities = []
        self.issue_member = True
        self.timeline = []
        self.refresh_rejected = False

    def __call__(self, request):
        if request.url.path == "/oauth/token":
            payload = parse_qs(request.content.decode())
            self.token_requests.append(payload)
            if payload["grant_type"] == ["refresh_token"] and self.refresh_rejected:
                return httpx.Response(400, json={"error": "invalid_grant"})
            count = len(self.token_requests)
            return httpx.Response(200, json={
                "access_token": f"access-token-{count}", "refresh_token": f"refresh-token-{count}",
                "scope": ",".join(LINEAR_SCOPES), "expires_in": 3600,
            })
        if request.url.path == "/oauth/revoke":
            self.revocations.append(parse_qs(request.content.decode()))
            return httpx.Response(200)
        body = json.loads(request.content)
        query, variables = body["query"], body["variables"]
        if "NerveLinearIdentity" in query:
            data = {"viewer": {"id": APP_USER, "organization": {"id": WORKSPACE_ID, "name": "Example"}}}
        elif "NerveIssueMember" in query:
            assert variables["issue"] == ISSUE
            data = {"issue": {"team": {"members": {"nodes": [{"id": MEMBER}] if self.issue_member else []}}}}
        elif "NerveActivity" in query:
            self.activities.append(variables["input"])
            self.timeline.append(variables["input"]["content"]["type"])
            data = {"agentActivityCreate": {"success": True}}
        elif "NerveMember" in query:
            data = {"user": {"id": MEMBER, "active": True, "app": False}}
        else:
            raise AssertionError(f"Unexpected request: {request.url.path} {query}")
        return httpx.Response(200, json={"data": data})


@pytest_asyncio.fixture
async def linear(db, monkeypatch):
    turns = Turns(db)
    router = ChannelRouter(turns)
    router.BATCH_DEBOUNCE = 0
    channel = LinearChannel(router, db, lambda: True)
    upstream = LinearUpstream()
    monkeypatch.setattr(_deps, "_deps", _deps.RouteDeps(turns, db, linear_channel=channel))
    monkeypatch.setattr(routes, "setup_required", lambda *args: False)
    monkeypatch.setattr(routes, "get_config", lambda: object())
    app = FastAPI()
    app.include_router(routes.router)
    app.include_router(routes.public_router)
    app.dependency_overrides[routes.require_account] = lambda: SimpleNamespace(actor_id="local-admin")
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP) as client,
    ):
        channel.api = LinearAPI(provider)
        try:
            yield SimpleNamespace(
                channel=channel, client=client, upstream=upstream, turns=turns, db=db, router=router,
            )
        finally:
            await channel.stop()


async def _connect(linear):
    saved = await linear.client.put(f"{SETUP}/app", json={
        "public_origin": APP, "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET, "webhook_secret": WEBHOOK_SECRET,
    })
    assert saved.status_code == 200
    assert saved.json()["client_secret_saved"] is True
    assert CLIENT_SECRET not in saved.text and WEBHOOK_SECRET not in saved.text
    auth = (await linear.client.post(f"{SETUP}/authorize")).json()
    query = parse_qs(urlsplit(auth["url"]).query)
    assert query["actor"] == ["app"] and query["redirect_uri"] == [APP + "/linear/oauth/callback"]
    state = query["state"][0]
    assert state != auth["attempt"]
    callback = await linear.client.get("/linear/oauth/callback", params={"state": state, "code": "oauth-code"})
    assert callback.status_code == 200
    assert callback.headers["cache-control"] == "no-store"
    oauth_data = linear.upstream.token_requests[-1]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(oauth_data["code_verifier"][0].encode()).digest())
    assert challenge.decode().rstrip("=") == query["code_challenge"][0]
    status = await linear.client.get(f"{SETUP}/authorize/{auth['attempt']}")
    assert status.json()["status"] == "succeeded"
    grant = await linear.db.get_linear_installation()
    assert grant.workspace_id == WORKSPACE_ID
    return grant


def _event(action: str = "created", *, text: str = "Read the issue", stop: bool = False) -> dict:
    return {
        "type": "AgentSessionEvent", "action": action, "oauthClientId": CLIENT_ID,
        "organizationId": WORKSPACE_ID, "webhookTimestamp": int(time.time() * 1000),
        "agentSession": {
            "id": LINEAR_SESSION, "issueId": ISSUE, "creatorId": MEMBER,
            "issue": {"identifier": "ENG-42", "title": "Example"},
        },
        **({"promptContext": text} if action == "created" else {
            "agentActivity": {"userId": MEMBER, "body": text, **({"signal": "stop"} if stop else {})},
        }),
    }


async def _send(linear, event, delivery_id=None, *, secret=WEBHOOK_SECRET):
    raw = json.dumps(event).encode()
    return await linear.client.post("/linear/webhook", content=raw, headers={
        "Linear-Signature": hmac.new(secret.encode(), raw, "sha256").hexdigest(),
        "Linear-Delivery": delivery_id or str(uuid4()),
    })


async def _wait_for(condition):
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_authorize_admit_resume_stop_and_disconnect(linear):
    grant = await _connect(linear)
    denied = await _send(linear, _event(), secret="wrong-key")
    assert denied.status_code == 401
    assert (await _send(linear, {**_event(), "webhookTimestamp": 0})).status_code == 401
    assert (await _send(linear, {**_event(), "oauthClientId": "other-app"})).status_code == 403
    assert (await _send(linear, {**_event(), "type": "Comment"})).status_code == 200
    await _send(linear, _event())  # Access is opt-in; a connected workspace alone is not enough.
    await linear.channel.start()
    await _wait_for(lambda: len(linear.upstream.activities) == 1)
    assert linear.upstream.activities[-1]["content"]["type"] == "error"
    assert not linear.turns.calls

    response = await linear.client.put(f"{SETUP}/members/{MEMBER}", json={
        "generation": grant.generation, "enabled": True,
    })
    assert response.status_code == 200
    linear.upstream.issue_member = False
    await _send(linear, _event())
    await _wait_for(lambda: len(linear.upstream.activities) == 2)
    assert not linear.turns.calls
    linear.upstream.issue_member = True

    delivery_id = str(uuid4())
    event = _event()
    for _ in range(2):
        assert (await _send(linear, event, delivery_id)).status_code == 200
    await _wait_for(lambda: len(linear.upstream.activities) == 4)
    assert linear.upstream.timeline[-2:] == ["thought", "response"]
    assert [message for _, message in linear.turns.calls] == ["Read the issue"]
    session = linear.turns.calls[0][0]
    await linear.db._write("UPDATE sessions SET last_activity_at = ? WHERE id = ?", (
        (datetime.now(UTC) - timedelta(days=2)).isoformat(), session,
    ))
    await _send(linear, _event("prompted", text="Follow up"))
    await _wait_for(lambda: len(linear.upstream.activities) == 5)
    assert linear.turns.calls[-1] == (session, "Follow up")

    await _send(linear, _event("prompted", text="Wait for Stop"))
    await _wait_for(lambda: len(linear.turns.calls) == 3)
    await _send(linear, _event("prompted", stop=True))
    await _wait_for(lambda: len(linear.upstream.activities) == 6)
    assert linear.turns.stop == [session]
    assert linear.upstream.activities[-1]["content"]["body"] == "Nerve stopped the current turn."

    response = await linear.client.post(f"{SETUP}/disconnect", json={"generation": grant.generation})
    assert response.json() == {"revoked": True}
    assert len(linear.upstream.revocations) == 2
    assert not await linear.db.get_linear_installation()
    assert not await linear.db.get_linear_members(WORKSPACE_ID)
    assert (await _send(linear, _event())).status_code == 200
    assert not await linear.db.get_linear_deliveries(time.time())


@pytest.mark.asyncio
async def test_stop_withdraws_a_turn_during_router_debounce(linear):
    grant = await _connect(linear)
    await linear.db.set_linear_member(grant.workspace_id, MEMBER, True)
    linear.router.BATCH_DEBOUNCE = 0.4
    await linear.channel.start()
    await _send(linear, _event())
    await _wait_for(lambda: (LINEAR_SESSION, False) in linear.channel._deliveries
                    and linear.channel._deliveries[(LINEAR_SESSION, False)].dispatched)
    await _send(linear, _event("prompted", stop=True))
    await _wait_for(lambda: len(linear.upstream.activities) == 2)
    await _wait_for(lambda: (LINEAR_SESSION, False) not in linear.channel._deliveries)
    assert linear.upstream.activities[-1]["content"]["body"] == "Nerve stopped the current turn."
    assert not linear.turns.calls and not linear.turns.stop


@pytest.mark.asyncio
async def test_reauthorize_preserves_members_and_ignores_old_revocation(linear):
    old = await _connect(linear)
    await linear.db.set_linear_member(WORKSPACE_ID, MEMBER, True)
    grant = await _connect(linear)
    assert grant.generation != old.generation
    assert await linear.db.get_linear_members(WORKSPACE_ID) == {MEMBER}
    assert (await linear.client.post(f"{SETUP}/disconnect", json={"generation": old.generation})).status_code == 409
    await linear.channel.start()
    lifecycle = {
        "type": "OAuthAuthorization", "action": "revoked", "organizationId": WORKSPACE_ID,
        "oauthClientId": CLIENT_ID, "webhookTimestamp": int(time.time() * 1000),
    }
    stale = datetime.fromtimestamp(old.authorized_at, UTC).isoformat()
    await _send(linear, {**lifecycle, "createdAt": stale})
    await _send(linear, _event())
    await _wait_for(lambda: len(linear.upstream.activities) == 2)
    assert (await linear.db.get_linear_installation()).generation == grant.generation
    await _send(linear, {**lifecycle, "createdAt": datetime.now(UTC).isoformat()})
    async with asyncio.timeout(4):
        while await linear.db.get_linear_installation():
            await asyncio.sleep(0.01)
    assert not await linear.db.get_linear_members(WORKSPACE_ID)


@pytest.mark.asyncio
async def test_token_refresh_and_revocation_status(linear):
    grant = await _connect(linear)
    await linear.db.set_linear_member(WORKSPACE_ID, MEMBER, True)
    await linear.db.refresh_linear_tokens(grant.generation, grant.access_token, grant.refresh_token, 0)
    await linear.channel.start()
    await _send(linear, _event())
    await _wait_for(lambda: len(linear.upstream.activities) == 2)
    current = await linear.db.get_linear_installation()
    assert current.refresh_token == "refresh-token-2" and current.generation == grant.generation
    linear.upstream.refresh_rejected = True
    await linear.db.refresh_linear_tokens(grant.generation, current.access_token, current.refresh_token, 0)
    await _send(linear, _event("prompted"))
    async with asyncio.timeout(4):
        while not (await linear.db.get_linear_installation()).needs_reauthorization:
            await asyncio.sleep(0.01)
    status = (await linear.client.get(SETUP)).json()
    assert status["workspace"]["needs_reauthorization"] is True
    assert "refresh-token" not in json.dumps(status)


@pytest.mark.asyncio
async def test_restarts_recover_pending_work_without_repeating_a_handed_off_turn(linear):
    grant = await _connect(linear)
    await linear.db.set_linear_member(WORKSPACE_ID, MEMBER, True)
    await _send(linear, _event(text="Already handed off"))
    first, = await linear.db.get_linear_deliveries(time.time())
    assert await linear.db.admit_linear_turn(first["seq"], grant.generation, MEMBER)
    await _send(linear, _event("prompted", text="Still pending"))
    await linear.channel.start()
    await _wait_for(lambda: len(linear.upstream.activities) == 1)
    assert [message for _, message in linear.turns.calls] == ["Still pending"]
    assert linear.upstream.activities[0]["content"]["body"] == "Answer: Still pending"
