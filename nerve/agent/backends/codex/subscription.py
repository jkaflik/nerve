"""Use Nerve's isolated Codex login for model discovery and OpenAI embeddings."""

import asyncio
import json
import os
from pathlib import Path

import httpx

from nerve.agent.backends.codex.appserver import CodexAppServerClient, CodexRpcError
from nerve.agent.backends.base import TransportDiedError
from nerve.config import CodexConfig

EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"
# The OAuth token can call /embeddings but does not have access to /models.
EMBEDDING_MODELS = ("text-embedding-3-small", "text-embedding-3-large")


def subscription_transport(codex: CodexConfig) -> CodexAppServerClient:
    home = Path(codex.home_dir).expanduser().resolve()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE")
        if name in os.environ
    }

    async def decline(method: str, params: dict) -> dict:
        return {"decision": "decline"}

    return CodexAppServerClient(
        bin_path=codex.bin_path, cwd=str(home), env={**env, "CODEX_HOME": str(home)},
        config_overrides=['forced_login_method="chatgpt"', 'cli_auth_credentials_store="file"'],
        server_request_handler=decline, request_timeout=15,
    )


async def subscription_models(codex: CodexConfig, *, embeddings: bool) -> dict:
    transport = subscription_transport(codex)
    try:
        await transport.start()
        account = await transport.request("account/read", {})
        if (account.get("account") or {}).get("type") != "chatgpt":
            return {"signed_in": False, "models": []}
        if embeddings:
            return {
                "signed_in": True,
                "models": [{"id": model, "label": model} for model in EMBEDDING_MODELS],
            }
        models = []
        cursor = None
        while True:
            result = await transport.request("model/list", {"cursor": cursor} if cursor else {})
            for entry in result.get("data", []):
                model = entry.get("model") or entry.get("id")
                if model and not entry.get("hidden"):
                    models.append({"id": model, "label": entry.get("displayName") or model})
            next_cursor = result.get("nextCursor")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return {"signed_in": True, "models": models}
    finally:
        await transport.close()


class CodexEmbeddingAuth(httpx.Auth):
    """Read the current token on each request; let Codex handle token rotation."""

    def __init__(self, codex: CodexConfig):
        self.codex = codex
        self._refresh_lock = asyncio.Lock()

    def _access_token(self) -> str:
        try:
            path = Path(self.codex.home_dir).expanduser() / "auth.json"
            auth = json.loads(path.read_text())
            token = auth["tokens"]["access_token"]
            if isinstance(token, str) and token:
                return token
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise RuntimeError("Sign in to ChatGPT in Nerve to use subscription embeddings.")

    async def _refresh(self, rejected_token: str) -> str:
        async with self._refresh_lock:
            token = self._access_token()
            if token != rejected_token:
                return token
            transport = subscription_transport(self.codex)
            try:
                await transport.start()
                await transport.request("account/read", {"refreshToken": True})
            except (CodexRpcError, TransportDiedError):
                raise RuntimeError("Codex could not refresh its ChatGPT login.") from None
            finally:
                await transport.close()
            return self._access_token()

    async def async_auth_flow(self, request):
        if request.method != "POST" or request.url != httpx.URL(EMBEDDINGS_URL):
            raise RuntimeError("Codex embedding credentials are only used with OpenAI embeddings.")
        token = self._access_token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            refreshed = await self._refresh(token)
            if refreshed != token:
                request.headers["Authorization"] = f"Bearer {refreshed}"
                yield request


class CodexEmbeddingClient:
    """memU embedding client backed by the same request the wizard tests."""

    def __init__(self, codex: CodexConfig, model: str):
        self.embed_model = model
        self._http = httpx.AsyncClient(timeout=30, auth=CodexEmbeddingAuth(codex))

    async def embed(self, inputs: list[str]) -> tuple[list[list[float]], None]:
        vectors = []
        for start in range(0, len(inputs), 128):
            batch = inputs[start:start + 128]
            response = await self._http.post(
                EMBEDDINGS_URL, json={"model": self.embed_model, "input": batch},
            )
            response.raise_for_status()
            items = sorted(response.json()["data"], key=lambda item: item["index"])
            if len(items) != len(batch):
                raise ValueError("OpenAI returned the wrong number of embeddings.")
            vectors.extend(item["embedding"] for item in items)
        return vectors, None

    async def close(self) -> None:
        await self._http.aclose()
