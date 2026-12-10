"""Swappable chat upstream (spec §2.4).

``LlmUpstream`` speaks the OpenAI chat-completions wire format to any
compatible server (Fireworks, Together, OpenRouter restricted to ZDR
endpoints, or a self-hosted vLLM): moving between them is a change of
``CBG_LLM_BASE_URL`` / ``CBG_LLM_PROVIDER`` only. Clients only ever see the
``cbg-*`` aliases; upstream names, URLs and keys never leave this module.

``CassetteUpstream`` replays recorded responses (``server/tests/cassettes``),
matched by specialist, lens, a prompt hash or prompt substrings, so every test
and the E2E stack run fully offline.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings

log = logging.getLogger("cbg.ai.upstream")


@dataclass(frozen=True, slots=True)
class ChatResult:
    content: str
    input_tokens: int
    output_tokens: int
    # The reply stopped at max_tokens (finish_reason "length"): its JSON is cut off
    truncated: bool = False


class UpstreamUnavailable(RuntimeError):
    """The upstream failed, timed out or its circuit is open. Never carries content."""


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def prompt_hash(messages: list[dict[str, str]]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class LlmUpstream:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.s = settings
        self.models = settings.llm_models
        self._url = settings.cbg_llm_base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {settings.cbg_llm_api_key}"} if settings.cbg_llm_api_key else {}
        self._client = httpx.AsyncClient(transport=transport, headers=headers)
        self.backoff_base = 0.5
        self._failures = 0
        self._open_until = 0.0

    def _timeout(self, alias: str) -> httpx.Timeout:
        total = self.s.cbg_llm_review_timeout_seconds if alias == "cbg-review" else self.s.cbg_llm_timeout_seconds
        return httpx.Timeout(total, connect=self.s.cbg_llm_connect_timeout_seconds)

    def _body(self, alias: str, messages: list[dict[str, str]], schema_name: str, schema: dict[str, Any],
              max_tokens: int) -> dict[str, Any]:
        m = self.models[alias]
        body: dict[str, Any] = {
            "model": m.upstream,
            "messages": messages,
            "max_tokens": max(1, min(max_tokens, m.max_output, self.s.cbg_ai_max_output_tokens)),
            "temperature": 0.4,
            "stream": False,
            "response_format": (
                {"type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
                if m.json_schema
                else {"type": "json_object"}
            ),
        }
        if self.s.cbg_llm_provider == "fireworks" and self.s.cbg_llm_reasoning_effort:
            # Reasoning tokens count against max_tokens; JSON answers need the room (see config).
            body["reasoning_effort"] = self.s.cbg_llm_reasoning_effort
        if self.s.cbg_llm_provider == "openrouter":
            # D3-1: route only to zero-data-retention endpoints that never collect data.
            body["provider"] = {"data_collection": "deny", "zdr": True}
        return body

    def _trip(self) -> None:
        self._failures += 1
        if self._failures >= self.s.cbg_llm_breaker_failures:
            self._open_until = time.monotonic() + self.s.cbg_llm_breaker_cooldown_seconds

    async def chat(
        self, alias: str, messages: list[dict[str, str]], *, schema_name: str, schema: dict[str, Any],
        max_tokens: int, meta: dict[str, Any] | None = None,
    ) -> ChatResult:
        if alias not in self.models:
            raise UpstreamUnavailable("unknown model alias")
        body = self._body(alias, messages, schema_name, schema, max_tokens)
        return await self._send(alias, body, sum(estimate_tokens(m["content"]) for m in messages))

    async def describe(self, alias: str, system: str, text: str, png: bytes, *, max_tokens: int) -> ChatResult:
        """Schema 13 (Branch Gallery): one image described in plain prose. OpenAI vision wire format
        (``image_url`` with a data URL); no response_format, since a description is free text."""
        if alias not in self.models:
            raise UpstreamUnavailable("unknown model alias")
        m = self.models[alias]
        url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        body: dict[str, Any] = {
            "model": m.upstream,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": url}}]},
            ],
            "max_tokens": max(1, min(max_tokens, m.max_output, self.s.cbg_ai_max_output_tokens)),
            "temperature": 0.2,
            "stream": False,
        }
        if self.s.cbg_llm_provider == "openrouter":
            body["provider"] = {"data_collection": "deny", "zdr": True}
        return await self._send(alias, body, estimate_tokens(system + text) + 800)

    async def _send(self, alias: str, body: dict[str, Any], prompt_estimate: int) -> ChatResult:
        if time.monotonic() < self._open_until:
            raise UpstreamUnavailable("circuit open")
        last = "error"
        for attempt in range(self.s.cbg_llm_retries + 1):
            if attempt:
                await asyncio.sleep(self.backoff_base * (2 ** (attempt - 1)) * (0.5 + random.random()))  # noqa: S311
            try:
                r = await self._client.post(self._url, json=body, timeout=self._timeout(alias))
            except httpx.TimeoutException:
                last = "timeout"
                continue
            except httpx.HTTPError as exc:
                last = type(exc).__name__
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"status {r.status_code}"
                continue
            if r.status_code != 200:
                self._trip()
                log.warning("llm upstream rejected request", extra={"cbg": {"status": r.status_code, "alias": alias}})
                raise UpstreamUnavailable(f"upstream status {r.status_code}")
            try:
                data = r.json()
                content = data["choices"][0]["message"]["content"] or ""
                finish = data["choices"][0].get("finish_reason")
            except (ValueError, KeyError, IndexError, TypeError):
                last = "malformed response"
                continue
            usage = data.get("usage") or {}
            self._failures = 0
            return ChatResult(
                content,
                int(usage.get("prompt_tokens") or prompt_estimate),
                int(usage.get("completion_tokens") or estimate_tokens(content)),
                truncated=finish == "length",
            )
        self._trip()
        log.warning("llm upstream failed", extra={"cbg": {"reason": last, "alias": alias}})
        raise UpstreamUnavailable(last)


@dataclass
class Cassette:
    name: str
    match: dict[str, Any]
    response: dict[str, Any]


@dataclass
class CassetteUpstream:
    """Offline upstream: replays the first cassette whose rules all match.
    ``calls`` records what was sent (tests assert prompt contents, never logs)."""

    cassettes: list[Cassette]
    calls: list[dict[str, Any]] = field(default_factory=list)
    models: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dir(cls, directory: str | Path, settings: Settings | None = None) -> CassetteUpstream:
        items: list[Cassette] = []
        for p in sorted(Path(directory).glob("*.json")):
            doc = json.loads(p.read_text(encoding="utf-8"))
            for c in doc if isinstance(doc, list) else [doc]:
                items.append(Cassette(c.get("name", p.stem), c.get("match", {}), c["response"]))
        return cls(items, models=dict(settings.llm_models) if settings else {})

    def _matches(self, c: Cassette, meta: dict[str, Any], prompt: str, phash: str) -> bool:
        m = c.match
        if "specialist" in m and m["specialist"] != meta.get("specialist"):
            return False
        if "lens" in m and m["lens"] != meta.get("lens"):
            return False
        if "schema" in m and m["schema"] != meta.get("schema"):
            return False
        if "prompt_sha256" in m and m["prompt_sha256"] != phash:
            return False
        return all(s in prompt for s in m.get("contains", []))

    async def chat(
        self, alias: str, messages: list[dict[str, str]], *, schema_name: str, schema: dict[str, Any],
        max_tokens: int, meta: dict[str, Any] | None = None,
    ) -> ChatResult:
        meta = meta or {}
        prompt = "\n".join(m["content"] for m in messages)
        phash = prompt_hash(messages)
        self.calls.append({"alias": alias, "messages": messages, "meta": meta, "schema_name": schema_name,
                           "max_tokens": max_tokens, "prompt_sha256": phash})
        for c in self.cassettes:
            if self._matches(c, meta, prompt, phash):
                if "error" in c.response:
                    raise UpstreamUnavailable(str(c.response["error"]))
                content = c.response["content"]
                text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                return ChatResult(text, estimate_tokens(prompt), estimate_tokens(text),
                                  truncated=bool(c.response.get("truncated")))
        empty = {"findings": []} if meta.get("schema") == "findings" else {
            "message": None, "questions": [], "ideas": [], "proposals": []}
        text = json.dumps(empty)
        return ChatResult(text, estimate_tokens(prompt), estimate_tokens(text))


    async def describe(self, alias: str, system: str, text: str, png: bytes, *, max_tokens: int) -> ChatResult:
        """Offline describe: the first cassette with ``"specialist": "describe-image"`` (an ``error`` makes the
        upstream fail), else a fixed description. ``calls`` keeps the PNG so tests can check it was cleaned."""
        meta = {"specialist": "describe-image"}
        self.calls.append({"alias": alias, "system": system, "text": text, "png": png, "meta": meta,
                           "max_tokens": max_tokens})
        for c in self.cassettes:
            if c.match.get("specialist") == "describe-image" and self._matches(c, meta, text, ""):
                if "error" in c.response:
                    raise UpstreamUnavailable(str(c.response["error"]))
                content = str(c.response["content"])
                return ChatResult(content, estimate_tokens(system + text) + 800, estimate_tokens(content))
        content = "A test image: a plain square in a single colour."
        return ChatResult(content, estimate_tokens(system + text) + 800, estimate_tokens(content))


def make_llm(settings: Settings) -> LlmUpstream | CassetteUpstream:
    if settings.cbg_llm_provider == "cassette":
        return CassetteUpstream.from_dir(settings.cbg_llm_cassette_dir or "tests/cassettes", settings)
    return LlmUpstream(settings)
