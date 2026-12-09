"""Branch Gallery (schema 13): POST /api/v1/ai/describe-image and the "Appearance (from image)" card line.

The image is checked, re-encoded as a metadata-free PNG and sent once to cbg-fast; nothing is stored or logged;
the call is metered as a generation; the gates are the AI gateway's. Offline: the cassette upstream and mock
transports only."""

from __future__ import annotations

import base64
import io
import json
import logging
import uuid

import httpx
from PIL import Image, PngImagePlugin

from app.ai import describe
from app.ai.canon import APPEARANCE, Canon, Rec, load_canon, render_card
from app.ai.upstream import LlmUpstream
from app.services import sync
from tests.ai_helpers import MARA, STORY_ID, ai, desktop_user, owner_rows, patch, synced_indexed
from tests.conftest import make_settings
from tests.helpers import fixture_bytes

SENTINEL = "SENTINEL-IMAGE-TEXT-7f3a"


def _image(fmt: str = "PNG", size: tuple[int, int] = (40, 30), *, meta: bool = False) -> bytes:
    img = Image.new("RGB", size, (200, 40, 40))
    buf = io.BytesIO()
    if fmt == "PNG" and meta:
        info = PngImagePlugin.PngInfo()
        info.add_text("Comment", SENTINEL)
        img.save(buf, "PNG", pnginfo=info)
    elif fmt == "JPEG" and meta:
        exif = Image.Exif()
        exif[0x010E] = SENTINEL  # ImageDescription
        img.save(buf, "JPEG", exif=exif)
    else:
        img.save(buf, fmt)
    return buf.getvalue()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


async def test_describe_cleans_the_image_and_stores_nothing(client, desktop_http, ctx, owner_engine, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    uid, _, sc = await desktop_user(client, desktop_http, ctx)
    blobs_before = (await owner_rows(owner_engine, "SELECT count(*) FROM blobs"))[0][0]
    for fmt in ("PNG", "JPEG", "WEBP"):
        r = await ai(sc)("POST", "/describe-image", json={"image_b64": _b64(_image(fmt, meta=fmt != "WEBP")), "kind": "character"})
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        body = r.json()
        assert set(body) == {"description", "model", "request_id"} and body["model"] == "cbg-fast"
        assert body["description"] == "A test image: a plain square in a single colour."
        call = ctx.llm.calls[-1]
        assert call["alias"] == "cbg-fast" and call["meta"] == {"specialist": "describe-image"}
        assert call["text"] == "Describe this image of a character."
        sent = Image.open(io.BytesIO(call["png"]))
        assert sent.format == "PNG" and sent.size == (40, 30)
        assert SENTINEL.encode() not in call["png"] and not sent.info.get("Comment") and not sent.getexif()
    # Nothing stored: no blob, no file, and the image never reaches a log line
    assert (await owner_rows(owner_engine, "SELECT count(*) FROM blobs"))[0][0] == blobs_before
    assert not any(tmp_path.rglob("*.png"))
    assert SENTINEL not in caplog.text and "A test image" not in caplog.text
    # Metered as one generation feature, counts only
    rows = await owner_rows(owner_engine, "SELECT requests, errors FROM ai_usage WHERE feature = 'describe-image' AND user_id = :u",
                            u=uuid.UUID(uid))
    assert [tuple(r) for r in rows] == [(3, 0)]


async def test_large_images_are_scaled_and_bad_input_refused(client, desktop_http, ctx):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    call = ai(sc)
    r = await call("POST", "/describe-image", json={"image_b64": _b64(_image("PNG", (3000, 1000)))})
    assert r.status_code == 200
    assert Image.open(io.BytesIO(ctx.llm.calls[-1]["png"])).size == (1568, 523)
    assert ctx.llm.calls[-1]["text"] == "Describe this image."

    ctx.settings.cbg_describe_max_bytes = 1000
    try:
        r = await call("POST", "/describe-image", json={"image_b64": _b64(_image("PNG", (400, 400)) + b"\0" * 2000)})
        assert r.status_code == 413 and r.json()["code"] == "image_too_large"
    finally:
        ctx.settings.cbg_describe_max_bytes = 4_000_000
    for bad, code, status in (
        ("not base64!", "unsupported_request", 400),
        (_b64(b"GIF89a" + b"\0" * 40), "image_unreadable", 422),
        (_b64(_image("GIF")), "image_unreadable", 422),
        (_b64(b"\x89PNG\r\n\x1a\n" + b"\0" * 50), "image_unreadable", 422),
    ):
        r = await call("POST", "/describe-image", json={"image_b64": bad})
        assert r.status_code == status and r.json()["code"] == code, (bad[:20], r.text)
    for body in ({"image_b64": ""}, {"image_b64": _b64(_image()), "kind": "spaceship"}, {"image_b64": _b64(_image()), "extra": 1}):
        r = await call("POST", "/describe-image", json=body)
        assert r.status_code in (400, 422), body


async def test_gates_upstream_failure_and_fair_use(client, desktop_http, ctx, owner_engine):
    uid, _, sc = await desktop_user(client, desktop_http, ctx)
    call = ai(sc)
    img = {"image_b64": _b64(_image())}
    ctx.settings.cbg_ai_enabled = False
    try:
        r = await call("POST", "/describe-image", json=img)
        assert r.status_code == 503 and r.json()["code"] == "ai_unavailable"
    finally:
        ctx.settings.cbg_ai_enabled = True

    # An upstream failure is 503, counted as an error
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(500, json={"error": "boom"})

    s = make_settings(cbg_llm_provider="fireworks", cbg_llm_base_url="https://api.fireworks.example/inference/v1",
                      cbg_llm_api_key="sk-upstream-secret", cbg_llm_retries=0,
                      cbg_llm_models="cbg-standard=acme/m1|32768|4096|1,cbg-fast=acme/vision|32768|2048|1,"
                                     "cbg-review=acme/m3|32768|4096|1")
    cassette = ctx.llm
    ctx.llm = LlmUpstream(s, transport=httpx.MockTransport(handler))
    try:
        r = await call("POST", "/describe-image", json=img)
        assert r.status_code == 503 and r.json()["code"] == "ai_unavailable"
        assert "sk-upstream-secret" not in r.text and "acme/vision" not in r.text
    finally:
        ctx.llm = cassette
    rows = await owner_rows(owner_engine, "SELECT errors FROM ai_usage WHERE feature = 'describe-image' AND user_id = :u",
                            u=uuid.UUID(uid))
    assert rows[0][0] == 1

    # Fair use: the shared burst bucket applies
    ctx.settings.cbg_ai_burst = 1
    try:
        codes = [(await call("POST", "/describe-image", json=img)).status_code for _ in range(3)]
        assert 429 in codes
    finally:
        ctx.settings.cbg_ai_burst = 20


async def test_vision_wire_format():
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "  A red  square.  "}}],
                                         "usage": {"prompt_tokens": 900, "completion_tokens": 5}})

    s = make_settings(cbg_llm_provider="fireworks", cbg_llm_base_url="https://api.fireworks.example/inference/v1",
                      cbg_llm_api_key="k", cbg_llm_models="cbg-standard=a/m1|32768|4096|1,cbg-fast=a/vision|32768|2048|1,"
                                                          "cbg-review=a/m3|32768|4096|1")
    up = LlmUpstream(s, transport=httpx.MockTransport(handler))
    png = _image()
    got = await up.describe("cbg-fast", describe.SYSTEM, "Describe this image.", png, max_tokens=400)
    assert (got.content, got.input_tokens, got.output_tokens) == ("  A red  square.  ", 900, 5)
    body = seen[0]
    assert body["model"] == "a/vision" and body["max_tokens"] == 400 and "response_format" not in body
    user = body["messages"][1]["content"]
    assert user[0] == {"type": "text", "text": "Describe this image."}
    assert user[1]["image_url"]["url"] == "data:image/png;base64," + _b64(png)
    assert describe.tidy("  “A red  square.”  ") == "A red square."
    assert len(describe.tidy("word " * 400)) <= 1201


def test_render_card_appearance_line():
    canon = Canon(project_id=uuid.uuid4(), user_id=uuid.uuid4(), kind="story", revision=1)
    rec = Rec("character", "characters", "data/story.json", "c1", "s1", {"name": "Mara", "image_asset_key": "img1"})
    assert APPEARANCE not in render_card(canon, rec)
    canon.image_descriptions["img1"] = "A tall woman in a  salt-stained coat."
    assert render_card(canon, rec).splitlines()[-1] == f"{APPEARANCE}: A tall woman in a salt-stained coat."
    other = Rec("character", "characters", "data/story.json", "c2", "s1", {"name": "Ilo", "image_refs": ["img1"]})
    assert APPEARANCE not in render_card(canon, other)  # only the primary image describes a record


async def test_load_canon_reads_approved_descriptions(client, desktop_http, ctx):
    def edit(doc: dict) -> None:
        t = doc["tables"]
        t["characters"][MARA]["image_asset_key"] = "img_mara"
        t["image_assets"] = {
            "img_mara": {"asset_key": "img_mara", "story_id": STORY_ID, "file_name": "mara.webp", "mime_type": "image/webp",
                         "width": 10, "height": 10, "byte_size": 10, "usage": "story",
                         "visual_description": "A woman with ash in her hair."},
            "img_ref": {"asset_key": "img_ref", "story_id": STORY_ID, "file_name": "mood.webp", "mime_type": "image/webp",
                        "width": 10, "height": 10, "byte_size": 10, "usage": "reference"},
        }

    data = patch(fixture_bytes("story-schema11.branch"), json_edits={"data/story.json": edit})
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    async with ctx.sessionmaker() as session:
        p = await sync.get_project(session, uuid.UUID(uid), uuid.UUID(sc.project_id))
        canon = await load_canon(ctx, session, p)
    assert canon.image_descriptions == {"img_mara": "A woman with ash in her hair."}
    assert f"{APPEARANCE}: A woman with ash in her hair." in render_card(canon, canon.record("character", MARA))
