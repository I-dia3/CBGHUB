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
import re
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


@dataclass(frozen=True, slots=True)
class ToolChatResult:
    """One round of the tool-calling chat: words, tool calls (OpenAI format, arguments as JSON text), or both."""
    content: str | None
    tool_calls: list[dict[str, Any]]
    input_tokens: int
    output_tokens: int
    truncated: bool = False


class UpstreamUnavailable(RuntimeError):
    """The upstream failed, timed out or its circuit is open. Never carries content."""


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


# A provider refusing ``reasoning_effort`` because the model always thinks (Fireworks' glm-5p3-flash: "thinking-only
# model; disabling thinking is not supported")
_THINKING_ONLY = re.compile(r"think|reason", re.IGNORECASE)


def _tool_calls(raw: Any) -> list[dict[str, Any]]:
    """A provider's tool calls in the OpenAI shape, arguments always JSON text (some send an object)."""
    out: list[dict[str, Any]] = []
    for c in raw if isinstance(raw, list) else []:
        fn = c.get("function") if isinstance(c, dict) else None
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
            continue
        args = fn.get("arguments")
        out.append({"id": str(c.get("id") or ""), "type": "function",
                    "function": {"name": fn["name"], "arguments": args if isinstance(args, str) else json.dumps(args or {})}})
    return out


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
        # Upstream models that refused reasoning_effort (they always think): never sent it again
        self._thinking_only: set[str] = set()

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
        self._effort(body)
        if self.s.cbg_llm_provider == "openrouter":
            # D3-1: route only to zero-data-retention endpoints that never collect data.
            body["provider"] = {"data_collection": "deny", "zdr": True}
        return body

    def _effort(self, body: dict[str, Any]) -> None:
        """Reasoning tokens count against max_tokens; JSON answers need the room (see config). A thinking-only model
        (it refused the setting once) never gets it."""
        if (self.s.cbg_llm_provider == "fireworks" and self.s.cbg_llm_reasoning_effort
                and body["model"] not in self._thinking_only):
            body["reasoning_effort"] = self.s.cbg_llm_reasoning_effort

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

    async def chat_tools(
        self, alias: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, tool_choice: str,
        max_tokens: int, meta: dict[str, Any] | None = None,
    ) -> ToolChatResult:
        """The tool-calling chat: one round in the OpenAI wire format (``tools`` + ``tool_calls``; no response_format)."""
        if alias not in self.models:
            raise UpstreamUnavailable("unknown model alias")
        m = self.models[alias]
        estimate = sum(estimate_tokens(str(x.get("content") or "")) for x in messages)
        # Phase 14 Stage 1: writing in a canvas has its own output ceiling (8,192), within the context window; Stage 1A:
        # so does a Desk turn that may draft (the Lead's write_canvas)
        if (meta or {}).get("specialist") == "canvas" or (meta or {}).get("drafting"):
            ceiling = min(self.s.cbg_ai_canvas_max_output_tokens, max(1, m.context_window - estimate - 512))
        else:
            ceiling = min(m.max_output, self.s.cbg_ai_max_output_tokens)
        body: dict[str, Any] = {
            "model": m.upstream,
            "messages": messages,
            "max_tokens": max(1, min(max_tokens, ceiling)),
            "temperature": 0.3,
            "stream": False,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice
        self._effort(body)
        if self.s.cbg_llm_provider == "openrouter":
            body["provider"] = {"data_collection": "deny", "zdr": True}

        def parse(data: dict[str, Any]) -> ToolChatResult:
            choice = data["choices"][0]
            msg = choice["message"]
            content = msg.get("content")
            if content is not None and not isinstance(content, str):
                raise TypeError("content")
            calls = _tool_calls(msg.get("tool_calls"))
            usage = data.get("usage") or {}
            return ToolChatResult(
                content or None, calls,
                int(usage.get("prompt_tokens") or estimate),
                int(usage.get("completion_tokens") or estimate_tokens((content or "") + json.dumps(calls))),
                truncated=choice.get("finish_reason") == "length",
            )

        return await self._send_with(alias, body, parse)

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
        def parse(data: dict[str, Any]) -> ChatResult:
            content = data["choices"][0]["message"]["content"] or ""
            finish = data["choices"][0].get("finish_reason")
            usage = data.get("usage") or {}
            return ChatResult(
                content,
                int(usage.get("prompt_tokens") or prompt_estimate),
                int(usage.get("completion_tokens") or estimate_tokens(content)),
                truncated=finish == "length",
            )

        return await self._send_with(alias, body, parse)

    async def _send_with(self, alias: str, body: dict[str, Any], parse: Any) -> Any:
        """POST with retries (timeouts, 429, 5xx, malformed replies), the circuit breaker, and the thinking-only rule:
        a 400 that refuses reasoning_effort is retried at once without it, and that model never gets it again."""
        if time.monotonic() < self._open_until:
            raise UpstreamUnavailable("circuit open")
        last = "error"
        attempt = 0
        quick = False
        while attempt < self.s.cbg_llm_retries + 1:
            if attempt and not quick:
                await asyncio.sleep(self.backoff_base * (2 ** (attempt - 1)) * (0.5 + random.random()))  # noqa: S311
            quick = False
            attempt += 1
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
            if r.status_code == 400 and "reasoning_effort" in body and _THINKING_ONLY.search(r.text or ""):
                self._thinking_only.add(str(body["model"]))
                body = {k: v for k, v in body.items() if k != "reasoning_effort"}
                log.info("llm model always thinks; reasoning_effort no longer sent", extra={"cbg": {"alias": alias}})
                attempt -= 1
                quick = True
                continue
            if r.status_code != 200:
                self._trip()
                log.warning("llm upstream rejected request", extra={"cbg": {"status": r.status_code, "alias": alias}})
                raise UpstreamUnavailable(f"upstream status {r.status_code}")
            try:
                out = parse(r.json())
            except (ValueError, KeyError, IndexError, TypeError):
                last = "malformed response"
                continue
            self._failures = 0
            return out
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


    async def chat_tools(
        self, alias: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, tool_choice: str,
        max_tokens: int, meta: dict[str, Any] | None = None,
    ) -> ToolChatResult:
        """Offline tool-calling chat: the first cassette with ``"specialist": "chat"`` whose rules match (``round``: how
        many rounds of tool calls came since the writer's message). Its response is ``{"message", "tool_calls"}``; with
        ``tool_choice`` "none" any tool calls are left out, as a provider would."""
        meta = {"specialist": "chat", **(meta or {})}
        prompt = "\n".join(str(m.get("content") or "") for m in messages)
        self.calls.append({"alias": alias, "messages": messages, "tools": tools, "tool_choice": tool_choice,
                           "meta": meta, "max_tokens": max_tokens})
        for c in self.cassettes:
            # Phase 14 Stage 1: a canvas round matches cassettes with "specialist": "canvas"; Stage 1A: a Desk round "desk"
            if c.match.get("specialist") not in ("chat", "canvas", "desk") or not self._matches(c, meta, prompt, ""):
                continue
            if "round" in c.match and c.match["round"] != meta.get("round"):
                continue
            if "error" in c.response:
                raise UpstreamUnavailable(str(c.response["error"]))
            calls = [] if tool_choice == "none" or not tools else _tool_calls(c.response.get("tool_calls"))
            msg = c.response.get("message")
            return ToolChatResult(msg, calls, estimate_tokens(prompt), estimate_tokens((msg or "") + json.dumps(calls)))
        return ToolChatResult("Here is a thought.", [], estimate_tokens(prompt), 5)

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
