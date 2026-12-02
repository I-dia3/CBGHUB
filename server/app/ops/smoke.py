"""``python -m app.cli smoke`` (spec §6.3): the automated part of the deployment smoke test.

Edge checks need no account. With a dedicated smoke-test account (``--email`` and
the password on stdin) it also checks the account, entitlement and sync, and can
run the two checks Phase 04 deferred to deployment:

* ``--tts-benchmark``: two concurrent readers, sentence by sentence, over a
  ~300-word scene — first audio < 1.5 s and ≥ 1.5× real time per reader;
* ``--image``: one live image from the configured ZDR provider, PNG with no metadata.

Nothing it sends is logged by the API; it prints only timings and pass/fail.
"""

from __future__ import annotations

import asyncio
import base64
import io
import secrets
import struct
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

FIRST_AUDIO_LIMIT = 1.5
REALTIME_MIN = 1.5
SCENE = (
    "Mara stepped onto the bridge as the wind rose. The river ran black and fast below her. "
    "Tobin waited at the far post with the lantern. Neither of them spoke. The planks groaned under her boots, "
    "and somewhere upstream a gull cried once and went quiet. She counted her steps to keep from looking down. "
    "Twenty. Thirty. The middle of the bridge dipped, and she felt the whole span sway with her weight. "
    "Stay close, Tobin had said, and she had promised she would. Now the promise felt like a rope. "
    "The rain began, thin and cold, and the lantern light broke into a hundred pieces on the water. "
)


@dataclass
class Report:
    results: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, ok, detail))

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.results)

    def render(self) -> str:
        width = max((len(n) for n, _, _ in self.results), default=10)
        lines = [f"{n.ljust(width)}  {'PASS' if ok else 'FAIL'}  {d}" for n, ok, d in self.results]
        lines.append(f"\n{len(self.results)} checks, {sum(not ok for _, ok, _ in self.results)} failed")
        return "\n".join(lines)


def wav_seconds(data: bytes) -> float:
    """Duration of a PCM WAV (reads the fmt and data chunks)."""
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return 0.0
    pos, rate, block, size = 12, 0, 0, 0
    while pos + 8 <= len(data):
        cid, clen = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        if cid == b"fmt ":
            rate = struct.unpack("<I", data[pos + 12:pos + 16])[0]
            block = struct.unpack("<H", data[pos + 20:pos + 22])[0]
        elif cid == b"data":
            size = min(clen, len(data) - pos - 8) if clen not in (0, 0xFFFFFFFF) else len(data) - pos - 8
            break
        pos += 8 + clen + (clen & 1)
    return size / (rate * block) if rate and block else 0.0


class Smoke:
    def __init__(self, site: str, api: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.site, self.api = site.rstrip("/"), api.rstrip("/")
        self.client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(120.0, connect=10.0),
                                        follow_redirects=False)
        self.report = Report()

    async def close(self) -> None:
        await self.client.aclose()

    # ------------------------------------------------------------------- edge ---
    async def edge(self) -> None:
        r = await self.client.get(self.site + "/")
        csp = r.headers.get("content-security-policy", "")
        self.report.add("landing page", r.status_code == 200 and "default-src" in csp and "unsafe-inline" not in csp,
                        f"status {r.status_code}; CSP {'set' if csp else 'missing'}")
        for path in ("/legal/terms", "/legal/privacy", "/legal/ip-charter", "/legal/processors"):
            r = await self.client.get(self.site + path)
            self.report.add(f"legal {path.rsplit('/', 1)[1]}", r.status_code == 200, f"status {r.status_code}")
        r = await self.client.get(self.api + "/healthz")
        self.report.add("api health", r.status_code == 200, f"status {r.status_code}")
        if self.api.startswith("https://"):
            self.report.add("hsts", "strict-transport-security" in r.headers, "")
        for path in ("/docs", "/openapi.json", "/__test__/clock"):
            r = await self.client.get(self.api + path)
            self.report.add(f"hidden {path}", r.status_code == 404, f"status {r.status_code}")
        r = await self.client.get(self.api + "/api/v1/apps")
        live = [a["app_id"] for a in r.json().get("apps", []) if a.get("available")] if r.status_code == 200 else []
        self.report.add("app catalogue", "branch" in live, f"live: {', '.join(live) or 'none'}")

    # ---------------------------------------------------------------- account ---
    def _csrf(self) -> dict[str, str]:
        token = next((c.value for c in self.client.cookies.jar if c.name == "cbg_csrf"), "")
        return {"X-CBG-CSRF": token or "", "Origin": self.site}

    async def sign_in(self, email: str, password: str) -> bool:
        r = await self.client.post(self.api + "/api/v1/auth/login", json={"email": email, "password": password},
                                   headers={"Origin": self.site})
        self.report.add("sign in", r.status_code == 200, f"status {r.status_code}")
        if r.status_code != 200:
            return False
        me = (await self.client.get(self.api + "/api/v1/me", headers={"Origin": self.site})).json()
        self.report.add("entitled", bool(me.get("entitlement", {}).get("entitled")),
                        str(me.get("entitlement", {}).get("code") or "ok"))
        q = await self.client.get(self.api + "/api/v1/sync/quota", headers={"Origin": self.site})
        self.report.add("sync quota", q.status_code == 200, f"status {q.status_code}")
        b = await self.client.get(self.api + "/api/v1/billing/subscription", headers={"Origin": self.site})
        self.report.add("billing status", b.status_code == 200,
                        f"{b.json().get('subscription_status')}" if b.status_code == 200 else f"status {b.status_code}")
        return True

    # ------------------------------------------------- Phase 04 deferred checks ---
    async def _reader(self, sentences: list[str]) -> tuple[float, float, float]:
        first, audio, started = None, 0.0, time.monotonic()
        for s in sentences:
            t = time.monotonic()
            r = await self.client.post(self.api + "/api/v1/audio/speech", headers=self._csrf(), json={
                "model": "cbg-voice", "voice": "af_heart", "input": s, "response_format": "wav"})
            if r.status_code != 200:
                raise RuntimeError(f"speech status {r.status_code}")
            first = time.monotonic() - t if first is None else first
            audio += wav_seconds(r.content)
        return first or 0.0, audio, time.monotonic() - started

    async def tts_benchmark(self, readers: int = 2) -> None:
        run = secrets.token_hex(3)  # unique text: never served from the sentence cache
        sentences = [f"{s.strip()}. Run {run}." for s in SCENE.split(".") if s.strip()]
        sentences = (sentences * 3)[:24]  # about 300 words
        try:
            results = await asyncio.gather(*[self._reader([f"{s} Reader {i}." for s in sentences])
                                             for i in range(readers)])
        except RuntimeError as exc:
            self.report.add("tts benchmark", False, str(exc))
            return
        for i, (first, audio, elapsed) in enumerate(results):
            rtf = audio / elapsed if elapsed else 0.0
            self.report.add(f"tts reader {i + 1}", first < FIRST_AUDIO_LIMIT and rtf >= REALTIME_MIN,
                            f"first audio {first:.2f}s; {audio:.1f}s audio in {elapsed:.1f}s = {rtf:.1f}x real time")

    async def image_check(self) -> None:
        r = await self.client.post(self.api + "/api/v1/images/generations", headers=self._csrf(), json={
            "model": "cbg-image-fast", "prompt": "Painterly. A stone bridge over a dark river at dusk. No text."})
        ok, detail = r.status_code == 200, f"status {r.status_code}"
        if ok:
            from PIL import Image

            raw = base64.b64decode(r.json()["data"][0]["b64_json"])
            img = Image.open(io.BytesIO(raw))
            ok = img.format == "PNG" and not img.getexif() and "exif" not in img.info
            detail = f"{img.size[0]}x{img.size[1]} PNG, metadata stripped" if ok else "metadata present"
        self.report.add("live image", ok, detail)


async def run(site: str, api: str, *, email: str | None = None, password: str | None = None, tts: bool = False,
              image: bool = False, transport: httpx.AsyncBaseTransport | None = None) -> Report:
    smoke = Smoke(site, api, transport=transport)
    try:
        await smoke.edge()
        if email and password and await smoke.sign_in(email, password):
            if tts:
                await smoke.tts_benchmark()
            if image:
                await smoke.image_check()
        elif tts or image:
            smoke.report.add("account checks", False, "--email and a password on stdin are required")
    finally:
        await smoke.close()
    return smoke.report


def as_dict(report: Report) -> list[dict[str, Any]]:
    return [{"check": n, "ok": ok, "detail": d} for n, ok, d in report.results]
