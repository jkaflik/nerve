"""Linear OAuth and GraphQL calls for the native agent channel."""

from __future__ import annotations

import base64
import hashlib
import math
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from nerve.db.linear import LinearApp

LINEAR_CALLBACK_PATH = "/linear/oauth/callback"
LINEAR_WEBHOOK_PATH = "/linear/webhook"
LINEAR_SCOPES = ("read", "write", "app:mentionable", "app:assignable")
LINEAR_AGENT_EVENTS = ("AgentSessionEvent", "OAuthAuthorization", "PermissionChange")
LINEAR_API = "https://api.linear.app"
GraphQL = Callable[[str, dict[str, Any] | None], Awaitable[dict[str, Any]]]


def public_https_origin(value: str) -> str:
    """Accept an HTTPS origin, not a URL carrying a path or credentials."""
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or "?" in value or "#" in value
            or re.search(r"[\s\\\x00-\x1f\x7f]", value)
        ):
            raise ValueError
        parsed.port  # urlsplit validates the port on access.
    except ValueError:
        raise ValueError("Enter a public HTTPS origin, without a path or credentials.") from None
    return f"https://{parsed.netloc}"


def authorization_url(app: LinearApp, state: str, verifier: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = urlencode({
        "response_type": "code",
        "client_id": app.client_id,
        "redirect_uri": app.public_origin + LINEAR_CALLBACK_PATH,
        "scope": ",".join(LINEAR_SCOPES),
        "actor": "app",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return f"https://linear.app/oauth/authorize?{query}"


class LinearAPIError(Exception):
    def __init__(
        self, message: str, *, retryable: bool = False, unauthorized: bool = False,
        retry_after: float = 0,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.unauthorized = unauthorized
        self.retry_after = retry_after


def object_value(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def text_value(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def required_text(value: object) -> str:
    text = text_value(value)
    if not text:
        raise LinearAPIError("Linear returned incomplete data.")
    return text


_ACTIVITY_CREATE = """
    mutation NerveActivity($input: AgentActivityCreateInput!) {
      agentActivityCreate(input: $input) { success }
    }
"""
_ACTIVE_HUMANS = "{active: {eq: true}, app: {eq: false}}"
_ISSUE_MEMBER = """
    query NerveIssueMember($issue: String!, $user: ID!) {
      issue(id: $issue) {
        team {
          members(first: 1, filter: {id: {eq: $user}, active: {eq: true}, app: {eq: false}}) {
            nodes { id }
          }
        }
      }
    }
"""


class LinearAPI:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def _post(self, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self.http.post(LINEAR_API + path, **kwargs)
        except httpx.RequestError:
            raise LinearAPIError("Linear could not be reached.", retryable=True) from None

    @staticmethod
    def _body(response: httpx.Response) -> dict[str, Any]:
        try:
            retry_after = min(300, max(0, float(response.headers.get("Retry-After", "0"))))
        except ValueError:
            retry_after = 0
        if response.status_code == 429 or response.status_code >= 500:
            raise LinearAPIError("Linear is temporarily unavailable.", retryable=True, retry_after=retry_after)
        if response.status_code == 401:
            raise LinearAPIError("Linear rejected the credentials.", unauthorized=True)
        try:
            body = object_value(response.json())
        except ValueError:
            raise LinearAPIError("Linear returned an invalid response.") from None
        if body.get("error") == "invalid_grant":
            raise LinearAPIError("Linear authorization has expired or was revoked.", unauthorized=True)
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            codes = {text_value(object_value(object_value(error).get("extensions")).get("code"))
                     for error in errors}
            if "RATELIMITED" in codes:
                raise LinearAPIError("Linear rate limited the request.", retryable=True, retry_after=retry_after)
            raise LinearAPIError(
                "Linear rejected the request.",
                unauthorized=bool(codes & {"UNAUTHENTICATED", "AUTHENTICATION_ERROR"}),
            )
        if not response.is_success or not body or body.get("error"):
            raise LinearAPIError("Linear rejected the request.")
        return body

    async def tokens(self, app: LinearApp, **form: str) -> tuple[str, str, float, set[str]]:
        response = await self._post("/oauth/token", data={
            "client_id": app.client_id, "client_secret": app.client_secret, **form,
        })
        body = self._body(response)
        try:
            expires_in = float(body["expires_in"])
            if not math.isfinite(expires_in) or expires_in <= 0:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise LinearAPIError("Linear did not supply a valid token lifetime.") from None
        scope = body.get("scope")
        scopes = set(text_value(scope).replace(",", " ").split())
        if isinstance(scope, list):
            scopes = {text_value(value) for value in scope}
        return required_text(body.get("access_token")), required_text(body.get("refresh_token")), expires_in, scopes

    async def revoke(self, token: str, kind: str) -> None:
        response = await self._post("/oauth/revoke", data={"token": token, "token_type_hint": kind})
        if response.status_code not in (200, 400):  # 400 also represents an already-revoked token.
            self._body(response)
            raise LinearAPIError("Linear did not confirm revocation.")

    async def graphql(self, token: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        response = await self._post(
            "/graphql", headers={"Authorization": f"Bearer {token}"},
            json={"query": query, "variables": variables or {}},
        )
        body = self._body(response)
        if not isinstance(body.get("data"), dict):
            raise LinearAPIError("Linear returned incomplete GraphQL data.")
        return body["data"]


async def check_issue_member(graphql: GraphQL, issue_id: str, user_id: str) -> bool:
    data = await graphql(_ISSUE_MEMBER, {"issue": issue_id, "user": user_id})
    team = object_value(object_value(data.get("issue")).get("team"))
    nodes = object_value(team.get("members")).get("nodes")
    return isinstance(nodes, list) and any(object_value(node).get("id") == user_id for node in nodes)


async def _nodes(
    graphql: GraphQL, query: str, path: tuple[str, ...], **variables: Any,
) -> AsyncIterator[dict[str, Any]]:
    after = None
    while True:
        connection = await graphql(query, {**variables, "after": after})
        for key in path:
            connection = object_value(connection.get(key))
        nodes = connection.get("nodes")
        page = object_value(connection.get("pageInfo"))
        if not isinstance(nodes, list) or not isinstance(page.get("hasNextPage"), bool):
            raise LinearAPIError("Linear returned an incomplete member directory.")
        for node in nodes:
            yield object_value(node)
        if not page["hasNextPage"]:
            return
        cursor = required_text(page.get("endCursor"))
        if cursor == after:
            raise LinearAPIError("Linear returned an invalid pagination cursor.")
        after = cursor


async def list_members(graphql: GraphQL) -> dict[str, str]:
    teams = """
        query NerveTeams($after: String) {
          teams(first: 50, after: $after) { nodes { id } pageInfo { hasNextPage endCursor } }
        }
    """
    members = """
        query NerveMembers($team: String!, $after: String) {
          team(id: $team) {
            members(first: 50, after: $after, filter: """ + _ACTIVE_HUMANS + """) {
              nodes { id name } pageInfo { hasNextPage endCursor }
            }
          }
        }
    """
    result = {}
    async for team in _nodes(graphql, teams, ("teams",)):
        async for member in _nodes(graphql, members, ("team", "members"), team=required_text(team.get("id"))):
            user_id = required_text(member.get("id"))
            result[user_id] = text_value(member.get("name")) or user_id
    return result


async def create_activity(
    graphql: GraphQL, activity_id: str, session_id: str, kind: str, body: str,
) -> None:
    try:
        data = await graphql(_ACTIVITY_CREATE, {"input": {
            "id": activity_id,
            "agentSessionId": session_id,
            "content": {"type": kind, "body": body},
            "ephemeral": kind == "thought",
        }})
        if object_value(data.get("agentActivityCreate")).get("success") is True:
            return
    except LinearAPIError as exc:
        if exc.retryable or exc.unauthorized:
            raise
        # The previous request may have been committed despite a lost response.
        # Confirm the same activity on the same session before calling it done.
        data = await graphql(
            "query NerveActivityExists($id: String!) { agentActivity(id: $id) { id agentSession { id } } }",
            {"id": activity_id},
        )
        activity = object_value(data.get("agentActivity"))
        if activity.get("id") == activity_id and object_value(activity.get("agentSession")).get("id") == session_id:
            return
        raise exc from None
    raise LinearAPIError("Linear did not accept the activity.")
