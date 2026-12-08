"""Embeddings (spec §3.3): an OpenAI-compatible ``/v1/embeddings`` client for a
hosted provider over https (Fireworks, qwen3-embedding-8b at 1024 dimensions) or
the self-hosted Qwen3-Embedding-0.6B (TEI; D3-3 as amended 2026-12-08), and a
deterministic offline fake for tests. Every vector is L2-normalised here, since
hosted providers return unnormalised vectors; text is never logged.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

import httpx

from app.config import Settings

QUERY_INSTRUCTION = "Instruct: Given a writer's request, retrieve the story passages and canon records it needs\nQuery: "


class EmbedError(RuntimeError):
    """The embedding service failed (no content in the message)."""


class Embedder(Protocol):
    model_id: str
    dims: int

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


def l2(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    if n == 0:
        return [1.0] + [0.0] * (len(v) - 1)
    return [x / n for x in v]


def to_pgvector(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6g}" for x in v) + "]"


_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_STOP = frozenset(
    "a an and are as at be but by did do does for from had has have he her his i in into is it its me my no not "
    "of on or our she so than that the their them then there they this to was we were what when where which who "
    "will with would you your".split()
)


class FakeEmbedder:
    """Feature hashing of normalised word unigrams and bigrams → 1024-d, L2-normalised.
    Deterministic, offline and lexically meaningful, so tests assert real rankings.
    ``calls`` / ``texts`` count work done (incremental-indexing tests)."""

    def __init__(self, model_id: str, dims: int = 1024) -> None:
        self.model_id = model_id
        self.dims = dims
        self.calls = 0
        self.texts = 0

    def vector(self, text: str) -> list[float]:
        words = [w for w in _WORD.findall(text.lower()) if w not in _STOP]
        tf: dict[str, float] = {}
        for w in words:
            tf[w] = tf.get(w, 0.0) + 1.0
        for a, b in zip(words, words[1:], strict=False):
            tf[f"{a} {b}"] = tf.get(f"{a} {b}", 0.0) + 0.5
        v = [0.0] * self.dims
        for f, n in tf.items():  # sublinear tf, unsigned buckets: cosine is never negative
            h = hashlib.sha256(f.encode()).digest()
            v[int.from_bytes(h[:4], "big") % self.dims] += 1.0 + math.log(n) if n >= 1 else n
        return l2(v)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        self.texts += len(texts)
        return [self.vector(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self.vector(text)


class HttpEmbedder:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.model_id = settings.cbg_embed_model_id
        self.dims = settings.cbg_embed_dims
        self._model = settings.cbg_embed_model
        self._url = settings.cbg_embed_base_url.rstrip("/") + "/embeddings"
        self._batch = max(1, settings.cbg_embed_batch)
        self._extra = {"dimensions": self.dims} if settings.cbg_embed_send_dimensions else {}
        key = settings.embed_api_key
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._client = httpx.AsyncClient(
            transport=transport, headers=headers, timeout=httpx.Timeout(60.0, connect=5.0)
        )

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self._batch):
            batch = texts[i : i + self._batch]
            try:
                r = await self._client.post(self._url, json={"model": self._model, "input": batch, **self._extra})
            except httpx.HTTPError as exc:
                raise EmbedError(f"embedding service unreachable ({type(exc).__name__})") from None
            if r.status_code != 200:
                raise EmbedError(f"embedding service returned {r.status_code}")
            data = sorted(r.json().get("data", []), key=lambda d: d.get("index", 0))
            if len(data) != len(batch):
                raise EmbedError("embedding service returned the wrong number of vectors")
            for d in data:
                vec = [float(x) for x in d["embedding"]]
                if len(vec) != self.dims:
                    raise EmbedError(f"embedding dimension {len(vec)} != {self.dims}")
                out.append(l2(vec))
        return out

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._embed(texts)

    async def embed_query(self, text: str) -> list[float]:
        return (await self._embed([QUERY_INSTRUCTION + text]))[0]


def make_embedder(settings: Settings) -> Embedder:
    if settings.cbg_embed_provider == "fake":
        return FakeEmbedder(settings.cbg_embed_model_id, settings.cbg_embed_dims)
    return HttpEmbedder(settings)
