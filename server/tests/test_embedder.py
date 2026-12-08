"""HttpEmbedder against a hosted provider (D3-3 as amended 2026-12-08): the `dimensions`
field, the bearer key, L2 normalisation of unnormalised vectors. No network: MockTransport."""

import json
import math
import os

import httpx
import pytest

from app.ai.embedder import QUERY_INSTRUCTION, EmbedError, HttpEmbedder
from app.config import Settings

FIREWORKS = "https://api.fireworks.ai/inference/v1"


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("CBG_"):
            monkeypatch.delenv(key)


def settings(**kw) -> Settings:
    return Settings(_env_file=None, cbg_llm_base_url=FIREWORKS, cbg_llm_api_key="fw-key", **kw)


class Provider:
    """Answers /v1/embeddings with unnormalised vectors (length 66.8, like qwen3-embedding-8b)."""

    def __init__(self, dims: int = 1024) -> None:
        self.dims = dims
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        data = [{"index": i, "embedding": [2.0 + i] * self.dims} for i in range(len(body["input"]))]
        return httpx.Response(200, json={"data": list(reversed(data)), "model": body["model"]})

    def body(self, n: int = 0) -> dict:
        return json.loads(self.requests[n].content)


async def test_hosted_provider_gets_dimensions_key_and_unit_vectors():
    p = Provider()
    e = HttpEmbedder(settings(cbg_embed_base_url=FIREWORKS, cbg_embed_send_dimensions=True,
                              cbg_embed_model="accounts/fireworks/models/qwen3-embedding-8b"),
                     transport=httpx.MockTransport(p))
    vecs = await e.embed_documents(["one", "two"])
    assert str(p.requests[0].url) == FIREWORKS + "/embeddings"
    assert p.requests[0].headers["authorization"] == "Bearer fw-key"
    assert p.body() == {"model": "accounts/fireworks/models/qwen3-embedding-8b", "input": ["one", "two"],
                        "dimensions": 1024}
    for v in vecs:
        assert len(v) == 1024 and math.isclose(math.sqrt(sum(x * x for x in v)), 1.0, rel_tol=1e-9)
    await e.embed_query("where is the ledger?")
    assert p.body(1)["input"] == [QUERY_INSTRUCTION + "where is the ledger?"]


async def test_local_tei_request_is_unchanged():
    p = Provider()
    e = HttpEmbedder(settings(), transport=httpx.MockTransport(p))  # http://embedder:80/v1, the defaults
    await e.embed_documents(["one"])
    assert p.body() == {"model": "Qwen/Qwen3-Embedding-0.6B", "input": ["one"]}
    assert "authorization" not in p.requests[0].headers


async def test_wrong_dimension_is_refused():
    e = HttpEmbedder(settings(cbg_embed_base_url=FIREWORKS), transport=httpx.MockTransport(Provider(dims=4096)))
    with pytest.raises(EmbedError, match="4096"):
        await e.embed_documents(["one"])
