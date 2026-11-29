"""Self-hosted Linear Agent channel: workspace authorization and delivery."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx

from nerve.channels.base import BaseChannel, ChannelCapability, InboundMessage, OutboundMessage, OutboundRefused
from nerve.channels.linear_api import (
    LINEAR_AGENT_EVENTS,
    LINEAR_CALLBACK_PATH,
    LINEAR_SCOPES,
    GraphQL,
    LinearAPI,
    LinearAPIError,
    authorization_url,
    check_issue_member,
    create_activity,
    list_members,
    object_value,
    required_text,
    text_value,
)
from nerve.channels.router import turn_stop_note
from nerve.db.linear import LinearApp, LinearInstallation

if TYPE_CHECKING:
    from nerve.channels.router import ChannelRouter
    from nerve.db import Database

logger = logging.getLogger(__name__)

MAX_WEBHOOK_BYTES = 512 * 1024
_DELIVERY_TTL = 7 * 86400
_WEBHOOK_AGE = 60
_FLOW_TTL = 600
_WORKERS = {False: 8, True: 4}
_IDENTITY_QUERY = "query NerveLinearIdentity { viewer { id organization { id name } } }"


class LinearConflict(Exception):
    """The requested operation no longer matches the current connection."""


class LinearWebhookError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class Authorization:
    actor_id: str
    attempt_id: str
    expires_at: float
    verifier: str = field(repr=False)
    status: str = "pending"
    detail: str | None = None


@dataclass
class Delivery:
    seq: int
    generation: str
    is_turn: bool
    task: asyncio.Task | None = None
    dispatched: bool = False
    stop_requested: bool = False
    running_session: str | None = None
    stop_decided: asyncio.Event = field(default_factory=asyncio.Event)

    def begin_turn(self, session_id: str) -> bool:
        if self.stop_requested:
            return False
        self.running_session = session_id
        return True


def _uuid(value: object) -> str:
    return str(UUID(text_value(value)))


def _session_event(payload: dict[str, Any], grant: LinearInstallation) -> tuple[str, bool, dict[str, str]] | None:
    action = payload.get("action")
    if action not in ("created", "prompted"):
        return None
    session = object_value(payload.get("agentSession"))
    activity = object_value(payload.get("agentActivity"))
    sender = activity.get("userId")
    if action == "created":
        sender = sender or session.get("creatorId")
    if session.get("organizationId", grant.workspace_id) != grant.workspace_id:
        raise LinearWebhookError("Linear session belongs to another workspace.", 403)
    if sender == grant.app_user_id:
        return None
    issue = object_value(session.get("issue"))
    try:
        session_id = _uuid(session.get("id"))
        issue_id = _uuid(session.get("issueId") or issue.get("id"))
        user_id = _uuid(sender)
    except ValueError:
        raise LinearWebhookError("Linear session event has incomplete identifiers.") from None
    stop = activity.get("signal") == "stop"
    title = " ".join(filter(None, (text_value(issue.get("identifier")), text_value(issue.get("title")))))[:240]
    if action == "created":
        prompt = text_value(payload.get("promptContext"))
        if not prompt:
            comment = object_value(session.get("comment"))
            prompt = "\n\n".join(filter(None, (title, text_value(issue.get("description")), text_value(comment.get("body")))))
        prompt = prompt or "Review the delegated Linear issue."
    else:
        content = activity.get("content")
        prompt = text_value(activity.get("body")) or text_value(content) or text_value(object_value(content).get("body"))
    if not stop and not prompt:
        return None
    return session_id, stop, {
        "kind": "stop" if stop else "turn", "issue_id": issue_id, "user_id": user_id,
        "title": title, "prompt": "" if stop else prompt[:60_000], "action": action,
    }


class LinearChannel(BaseChannel):
    """Map Linear Agent Sessions to Nerve sessions; the router still runs turns."""

    name = "linear"
    capabilities = ChannelCapability(0)

    def __init__(self, router: ChannelRouter, db: Database, can_store_secrets: Callable[[], bool]) -> None:
        self.router = router
        self.db = db
        self._can_store_secrets = can_store_secrets
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._flows: dict[str, Authorization] = {}
        self._worker: asyncio.Task | None = None
        self._deliveries: dict[tuple[str, bool], Delivery] = {}
        self._next_prune = 0.0
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(8), follow_redirects=False)
        self.api = LinearAPI(self._http)

    @property
    def available(self) -> bool:
        return self.db.state_secured and self._can_store_secrets()

    async def start(self) -> None:
        await self.db.recover_linear_deliveries()
        self.router.register(self)
        self._worker = asyncio.create_task(self._drain(), name="linear-deliveries")

    async def stop(self) -> None:
        tasks = [delivery.task for delivery in self._deliveries.values() if delivery.task is not None]
        if self._worker is not None:
            tasks.append(self._worker)
            self._worker = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.router.unregister(self)
        await self._http.aclose()

    async def send(self, message: OutboundMessage) -> None:
        # Replies go through the verified delivery that owns their Agent Session.
        raise OutboundRefused("Linear accepts replies to an active Agent Session only.")

    def _expire_flows(self) -> None:
        now = time.monotonic()
        self._flows = {
            key: flow for key, flow in self._flows.items() if flow.status == "processing" or flow.expires_at > now
        }

    def _cancel_flows(self) -> None:
        for flow in self._flows.values():
            if flow.status == "pending":
                flow.status = "cancelled"
                flow.verifier = ""

    async def save_app(self, origin: str, client_id: str, client_secret: str, webhook_secret: str) -> None:
        async with self._lock:
            app = await self.db.get_linear_app()
            connected = await self.db.get_linear_installation()
            if not self.available:
                raise LinearConflict("This Nerve instance cannot store Linear credentials.")
            if connected and app and app.client_id != client_id:
                raise LinearConflict("Disconnect the workspace before changing the OAuth Client ID.")
            same_app = app is not None and app.client_id == client_id
            updated = LinearApp(
                origin, client_id,
                client_secret or (app.client_secret if same_app else ""),
                webhook_secret or (app.webhook_secret if same_app else ""),
            )
            if updated != app:
                await self.db.save_linear_app(updated)
                self._cancel_flows()
                if connected and app and (origin != app.public_origin or webhook_secret):
                    await self.db.clear_linear_webhook_status(connected.generation)

    async def begin_authorization(self, actor_id: str) -> tuple[str, str]:
        async with self._lock:
            app = await self.db.get_linear_app()
            if not self.available or not app or not app.client_secret or not app.webhook_secret:
                raise LinearConflict("Save the Linear app credentials before connecting.")
            self._expire_flows()
            self._cancel_flows()
            if len(self._flows) >= 32:
                self._flows.pop(next(iter(self._flows)))
            state = secrets.token_urlsafe(32)
            verifier = secrets.token_urlsafe(48)
            attempt = secrets.token_urlsafe(18)
            self._flows[state] = Authorization(actor_id, attempt, time.monotonic() + _FLOW_TTL, verifier)
            return attempt, authorization_url(app, state, verifier)

    def _find_attempt(self, actor_id: str, attempt: str) -> Authorization | None:
        self._expire_flows()
        return next(
            (flow for flow in self._flows.values() if flow.actor_id == actor_id and flow.attempt_id == attempt),
            None,
        )

    def authorization_status(self, actor_id: str, attempt: str) -> dict[str, str | None]:
        flow = self._find_attempt(actor_id, attempt)
        return {"status": flow.status, "detail": flow.detail} if flow else {"status": "expired", "detail": None}

    async def cancel_authorization(self, actor_id: str, attempt: str) -> dict[str, str | None]:
        async with self._lock:
            flow = self._find_attempt(actor_id, attempt)
            if flow and flow.status == "pending":
                flow.status = "cancelled"
                flow.verifier = ""
            return {"status": flow.status, "detail": flow.detail} if flow else {"status": "expired", "detail": None}

    async def finish_authorization(self, state: str, code: str, denied: bool) -> str:
        async with self._lock:
            self._expire_flows()
            flow = self._flows.get(state)
            if not flow or not self.available:
                return "expired"
            if flow.status != "pending":
                return flow.status
            verifier, flow.verifier = flow.verifier, ""
            if denied or not code:
                flow.status = "error"
                flow.detail = "Linear authorization was declined or incomplete."
                return flow.status
            flow.status = "processing"
            try:
                await self._install(code, verifier)
            except (LinearAPIError, LinearConflict) as exc:
                flow.status, flow.detail = "error", str(exc)
            except asyncio.CancelledError:
                flow.status, flow.detail = "error", "Linear authorization was interrupted."
                raise
            except Exception:
                logger.exception("Could not save the Linear installation")
                flow.status, flow.detail = "error", "Nerve could not save the Linear installation."
            else:
                flow.status = "succeeded"
            finally:
                flow.expires_at = time.monotonic() + _FLOW_TTL
            return flow.status

    async def _install(self, code: str, verifier: str) -> None:
        app = await self.db.get_linear_app()
        existing = await self.db.get_linear_installation()
        if app is None:
            raise LinearConflict("The Linear app configuration is missing.")
        authorized_at = time.time()
        access, refresh, expires_in, scopes = await self.api.tokens(
            app, grant_type="authorization_code", code=code, code_verifier=verifier,
            redirect_uri=app.public_origin + LINEAR_CALLBACK_PATH,
        )
        if set(LINEAR_SCOPES) - scopes:
            raise LinearConflict("Linear did not grant all required permissions. Reauthorize the workspace.")
        viewer = object_value((await self.api.graphql(access, _IDENTITY_QUERY)).get("viewer"))
        org = object_value(viewer.get("organization"))
        workspace_id = required_text(org.get("id"))
        if existing and workspace_id != existing.workspace_id:
            await self._revoke_tokens(access, refresh)
            raise LinearConflict("This Nerve instance already has a workspace. Disconnect it before switching.")
        if not self.available:
            await self._revoke_tokens(access, refresh)
            raise LinearConflict("This Nerve instance can no longer store Linear credentials.")
        grant = LinearInstallation(
            workspace_id, required_text(org.get("name")), required_text(viewer.get("id")),
            str(uuid4()), authorized_at, access, refresh, authorized_at + expires_in,
        )
        await self.db.save_linear_installation(grant)
        self._wake.set()

    async def _revoke_tokens(self, access: str, refresh: str) -> bool:
        results = await asyncio.gather(
            self.api.revoke(access, "access_token"), self.api.revoke(refresh, "refresh_token"),
            return_exceptions=True,
        )
        return all(result is None for result in results)

    async def disconnect(self, generation: str) -> bool:
        async with self._lock:
            grant = await self._installation(generation, allow_revoked=True)
            self._cancel_flows()
            await self.db.remove_linear_installation(grant.generation)
            return await self._revoke_tokens(grant.access_token, grant.refresh_token)

    async def _installation(self, generation: str, *, allow_revoked: bool = False) -> LinearInstallation:
        grant = await self.db.get_linear_installation()
        if not self.available or not grant or grant.generation != generation:
            raise LinearConflict("The Linear connection changed. Refresh and try again.")
        if grant.needs_reauthorization and not allow_revoked:
            raise LinearConflict("Reauthorize the Linear workspace to reconnect.")
        return grant

    async def _refresh_token(self, generation: str, failed_token: str | None = None) -> str:
        async with self._lock:
            grant = await self._installation(generation)
            fresh = grant.expires_at > time.time() + 60
            if fresh and (failed_token is None or grant.access_token != failed_token):
                return grant.access_token
            app = await self.db.get_linear_app()
            if not app:
                raise LinearConflict("The Linear app configuration is missing.")
            try:
                access, refresh, lifetime, _ = await self.api.tokens(
                    app, grant_type="refresh_token", refresh_token=grant.refresh_token,
                )
            except LinearAPIError as exc:
                if exc.unauthorized:
                    await self.db.mark_linear_reauthorization(generation)
                raise
            await self.db.refresh_linear_tokens(generation, access, refresh, time.time() + lifetime)
            return access

    def _graphql(self, generation: str) -> GraphQL:
        async def call(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
            grant = await self._installation(generation)
            token = grant.access_token
            if grant.expires_at <= time.time() + 60:
                token = await self._refresh_token(generation)
            try:
                return await self.api.graphql(token, query, variables)
            except LinearAPIError as exc:
                if not exc.unauthorized:
                    raise
            token = await self._refresh_token(generation, failed_token=token)
            try:
                return await self.api.graphql(token, query, variables)
            except LinearAPIError as exc:
                if exc.unauthorized:
                    await self.db.mark_linear_reauthorization(generation)
                raise

        return call

    async def members(self, generation: str) -> list[dict[str, str | bool]]:
        grant = await self._installation(generation)
        names = await list_members(self._graphql(generation))
        await self._installation(generation)
        allowed = await self.db.get_linear_members(grant.workspace_id)
        return [
            {"id": user, "name": names.get(user, user), "active": user in names, "enabled": user in allowed}
            for user in sorted(names.keys() | allowed, key=lambda user: (names.get(user, user).casefold(), user))
        ]

    async def set_member(self, generation: str, user_id: str, enabled: bool) -> None:
        if enabled:
            data = await self._graphql(generation)(
                "query NerveMember($id: String!) { user(id: $id) { id active app } }", {"id": user_id},
            )
            member = object_value(data.get("user"))
            if member.get("id") != user_id or member.get("active") is not True or member.get("app") is not False:
                raise LinearConflict("Only active human Linear members may use the agent.")
        async with self._lock:
            grant = await self._installation(generation, allow_revoked=not enabled)
            await self.db.set_linear_member(grant.workspace_id, user_id, enabled)

    async def receive(self, raw: bytes, signature: str, delivery_id: str) -> None:
        app = await self.db.get_linear_app()
        if not self.available or not app or not app.webhook_secret:
            raise LinearWebhookError("Linear webhook is not configured.", 404)
        expected = hmac.new(app.webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", signature) or not hmac.compare_digest(signature.lower(), expected):
            raise LinearWebhookError("Invalid Linear webhook signature.", 401)
        if not delivery_id or len(delivery_id) > 200:
            raise LinearWebhookError("Missing or invalid Linear delivery ID.")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise LinearWebhookError("Invalid Linear webhook body.") from None
        if not isinstance(payload, dict):
            raise LinearWebhookError("Invalid Linear webhook body.")
        now = time.time()
        timestamp = payload.get("webhookTimestamp")
        if type(timestamp) not in (float, int) or not (
            (now - _WEBHOOK_AGE) * 1000 <= timestamp <= (now + _WEBHOOK_AGE) * 1000
        ):
            raise LinearWebhookError("Stale Linear webhook.", 401)
        if payload.get("type") not in LINEAR_AGENT_EVENTS:
            return
        if payload.get("oauthClientId") != app.client_id:
            raise LinearWebhookError("Webhook belongs to a different Linear app.", 403)
        grant = await self.db.get_linear_installation()
        if not grant or grant.workspace_id != payload.get("organizationId"):
            return
        if payload["type"] == "AgentSessionEvent":
            event = _session_event(payload, grant)
        elif payload["type"] == "OAuthAuthorization" and payload.get("action") in (
            "remove", "removed", "revoke", "revoked",
        ):
            event = ("", True, {"kind": "revoked", "created_at": text_value(payload.get("createdAt"))})
        else:
            event = None  # Members are checked against live team access on every turn.
        if event:
            conversation, priority, data = event
            await self.db.enqueue_linear_delivery(grant.generation, delivery_id, conversation, priority, data, now)
            self._wake.set()

    async def _drain(self) -> None:
        while True:
            self._wake.clear()
            timeout = 60.0
            try:
                now = time.time()
                if self.available:
                    if now >= self._next_prune:
                        await self.db.prune_linear_deliveries(now - _DELIVERY_TTL)
                        self._next_prune = now + 3600
                    counts = {priority: sum(key[1] == priority for key in self._deliveries) for priority in _WORKERS}
                    for row in await self.db.get_linear_deliveries(now):
                        priority = bool(row["priority"])
                        key = (row["conversation"], priority)
                        if key in self._deliveries or counts[priority] >= _WORKERS[priority]:
                            continue
                        if row["ready_at"] > now:
                            timeout = min(timeout, row["ready_at"] - now)
                            continue
                        delivery = self._deliveries[key] = Delivery(
                            row["seq"], row["generation"], is_turn=not priority and row["state"] == "pending",
                        )
                        counts[priority] += 1
                        delivery.task = asyncio.create_task(self._deliver(key, row, delivery))
                        delivery.task.add_done_callback(self._log_delivery_error)
            except Exception:
                logger.exception("Could not read the Linear delivery queue")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except TimeoutError:
                pass

    @staticmethod
    def _log_delivery_error(task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Could not update the Linear delivery queue", exc_info=error)

    async def _deliver(self, key: tuple[str, bool], row: dict[str, Any], delivery: Delivery) -> None:
        seq = row["seq"]
        try:
            if row["state"] == "reply":
                reply = json.loads(row["reply"])
                await self._activity(row, reply["kind"], reply["body"], "final")
                await self.db.finish_linear_delivery(seq)
            else:
                event = json.loads(row["payload"])
                await self._dispatch(row, event, delivery)
        except LinearConflict:
            await self.db.finish_linear_delivery(seq)
        except LinearAPIError as exc:
            if exc.retryable and row["attempts"] < 5:
                delay = max(2 ** row["attempts"], exc.retry_after)
                await self.db.retry_linear_delivery(seq, time.time() + delay)
            elif row["state"] == "pending" and not exc.unauthorized:
                await self.db.save_linear_reply(seq, {"kind": "error", "body": "Nerve could not process this Linear request."})
            else:
                logger.warning("Linear delivery %s failed: %s", seq, exc)
                await self.db.finish_linear_delivery(seq)
        except Exception:
            logger.exception("Linear delivery %s failed", seq)
            if delivery.dispatched:
                await self.db.save_linear_reply(seq, {"kind": "error", "body": "Nerve could not complete this turn."})
            else:
                await self.db.finish_linear_delivery(seq)
        finally:
            self._deliveries.pop(key, None)
            self._wake.set()

    async def _dispatch(self, row: dict[str, Any], event: dict[str, str], delivery: Delivery) -> None:
        generation = row["generation"]
        grant = await self._installation(generation, allow_revoked=event["kind"] == "revoked")
        if event["kind"] == "revoked":
            await self._handle_revocation(grant, event["created_at"])
            await self.db.finish_linear_delivery(delivery.seq)
            return
        user_id = event["user_id"]
        allowed = await self.db.get_linear_members(grant.workspace_id)
        if user_id not in allowed or not await check_issue_member(self._graphql(generation), event["issue_id"], user_id):
            await self.db.save_linear_reply(delivery.seq, {
                "kind": "error", "body": "You don't have access to Nerve for this issue. Ask your Nerve administrator.",
            })
            return
        channel_key = f"linear:{grant.workspace_id}:{row['conversation']}"
        if event["kind"] == "stop":
            if await self.db.admit_linear_turn(delivery.seq, generation, user_id):
                delivery.dispatched = True
                await self._handle_stop(row)
            else:
                await self.db.finish_linear_delivery(delivery.seq)
            return
        session_id = await self.router.get_last_session(channel_key)
        if event["action"] == "created" and not delivery.stop_requested:
            await self._activity(row, "thought", "Nerve received your request.", "start")
        if delivery.stop_requested or not await self.db.admit_linear_turn(delivery.seq, generation, user_id):
            await self.db.finish_linear_delivery(delivery.seq)
            return
        delivery.dispatched = True
        answer = await self.router.handle_message(InboundMessage(
            channel_name=self.name, channel_key=channel_key, sender_id=user_id,
            text=event["prompt"], session_id=session_id, conversation_title=event["title"],
            post_answer=False, begin_turn=delivery.begin_turn,
        ))
        delivery.is_turn = False
        if delivery.stop_requested:
            await delivery.stop_decided.wait()
        if delivery.stop_requested:
            await self.db.finish_linear_delivery(delivery.seq)
        else:
            await self.db.save_linear_reply(delivery.seq, {
                "kind": "response" if answer.strip() else "error",
                "body": answer[:30_000] if answer.strip() else "Nerve finished the turn without a response.",
            })

    async def _handle_stop(self, row: dict[str, Any]) -> None:
        active = self._deliveries.get((row["conversation"], False))
        stopped = False
        note = None
        if active and active.is_turn and active.generation == row["generation"] and active.seq < row["seq"]:
            active.stop_decided.clear()
            active.stop_requested = True
            try:
                if active.running_session is None:
                    stopped = True
                else:
                    outcome = await self.router.stop_turn(active.running_session)
                    stopped = outcome.get("turn") in ("stopped", "killed")
                    note = turn_stop_note(outcome, active.running_session)
            finally:
                active.stop_requested = stopped
                active.stop_decided.set()
        await self.db.save_linear_reply(row["seq"], {
            "kind": "error" if note else "response",
            "body": note or ("Nerve stopped the current turn." if stopped else "No Nerve turn is running."),
        })

    async def _handle_revocation(self, grant: LinearInstallation, timestamp: str) -> None:
        try:
            revoked_at = datetime.fromisoformat(timestamp)
        except ValueError:
            return
        if revoked_at.tzinfo is None or revoked_at.timestamp() < grant.authorized_at:
            return
        async with self._lock:
            await self.db.remove_linear_installation(grant.generation)

    async def _activity(self, row: dict[str, Any], kind: str, body: str, stage: str) -> None:
        activity_id = str(uuid5(NAMESPACE_URL, f"nerve:linear:{row['delivery_id']}:{stage}"))
        await create_activity(self._graphql(row["generation"]), activity_id, row["conversation"], kind, body)
