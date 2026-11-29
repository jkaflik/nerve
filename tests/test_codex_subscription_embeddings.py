import json
from unittest.mock import AsyncMock

import httpx
import pytest

from nerve.agent.backends.codex.subscription import EMBEDDINGS_URL, CodexEmbeddingAuth
from nerve.config import CodexConfig


@pytest.mark.asyncio
async def test_embeddings_pin_the_destination_and_retry_with_a_refreshed_token(tmp_path, monkeypatch):
    (tmp_path / "auth.json").write_text(json.dumps({"tokens": {"access_token": "initial-token"}}))
    auth = CodexEmbeddingAuth(CodexConfig(home_dir=str(tmp_path)))
    refresh = AsyncMock(return_value="refreshed-token")
    monkeypatch.setattr(auth, "_refresh", refresh)
    requests = []

    def respond(request):
        requests.append(request.headers["Authorization"])
        return httpx.Response(401 if len(requests) == 1 else 200)

    async with httpx.AsyncClient(auth=auth, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(RuntimeError, match="only used with OpenAI embeddings"):
            await client.post("https://proxy.invalid/v1/embeddings")
        response = await client.post(EMBEDDINGS_URL, json={"input": ["sample"]})

    assert response.status_code == 200
    assert requests == ["Bearer initial-token", "Bearer refreshed-token"]
    refresh.assert_awaited_once_with("initial-token")
