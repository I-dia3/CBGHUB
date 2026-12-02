"""Phase 04 Visual Studio (spec §4, §9.2): OpenAI shape, clean PNG with no metadata,
nothing stored, entity prompts from canon, refusals, upstream adapters and failures,
entitlement, kill switch and fair use — offline (fake upstream + mock transports)."""

from __future__ import annotations

import base64
import hashlib
import io
import json

import httpx
from PIL import Image

from app.ai import images, promptcraft
from app.services import admin
from app.services.audit import Actor, RequestMeta
from tests.ai_helpers import MARA, desktop_user, owner_rows, story, synced_indexed
from tests.conftest import make_settings
from tests.helpers import get_user

WORLD = "world_1796181406769_ux5xr9sk30o"


def gen(sc, **body):  # noqa: ANN001, ANN003, ANN201
    return sc.call("POST", "/api/v1/images/generations", json={"model": "cbg-image", "prompt": "A quiet harbour.", **body})


def png_of(b64: str) -> Image.Image:
    img = Image.open(io.BytesIO(base64.b64decode(b64)))
    img.load()
    return img


async def test_generations_png_no_metadata_nothing_stored(client, desktop_http, ctx, owner_engine, tmp_path):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    before = (await owner_rows(owner_engine, "SELECT count(*) FROM blobs"))[0][0]
    r = await gen(sc, size="1536x1024")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"created", "data"} and set(body["data"][0]) == {"b64_json"}
    img = png_of(body["data"][0]["b64_json"])
    assert img.format == "PNG" and "exif" not in img.info and not img.getexif()  # provider EXIF stripped
    assert ctx.images.calls[-1]["width"] == 1536 and ctx.images.calls[-1]["height"] == 1024
    assert (await owner_rows(owner_engine, "SELECT count(*) FROM blobs"))[0][0] == before
    assert not any((tmp_path / "blobs").rglob("*.png"))
    alias = await sc.call("POST", "/api/v1/ai/openai/v1/images/generations",
                          json={"model": "cbg-image-fast", "prompt": "Fog."})
    assert alias.status_code == 200
    for bad in ({"response_format": "url"}, {"n": 2}, {"size": "512x512"}, {"model": "dall-e-3"}, {"prompt": ""},
                {"prompt": "x" * 2001}):
        r = await gen(sc, **bad)
        assert r.status_code == 400 and r.json()["code"] == "unsupported_request", bad


async def test_refusal_and_upstream_failure(client, desktop_http, ctx, owner_engine):
    uid, _, sc = await desktop_user(client, desktop_http, ctx)
    r = await gen(sc, prompt="Please REFUSE-ME now.")
    assert r.status_code == 422 and r.json()["code"] == "image_refused"
    ctx.images.fail = True
    r = await gen(sc)
    assert r.status_code == 503 and r.json()["code"] == "ai_unavailable"
    usage = (await owner_rows(owner_engine, "SELECT dropped, errors, images FROM ai_usage WHERE feature = 'images'"))[0]
    assert tuple(usage) == (1, 1, 0)


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (1, 2, 3)).save(buf, "PNG")
    return buf.getvalue()


async def test_provider_adapters_and_swap(client, desktop_http, ctx):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    seen: list[httpx.Request] = []
    png = _png_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = json.loads(req.content)
        if "REFUSE" in body["prompt"]:
            return httpx.Response(400, json={"error": "NSFW content detected by safety filter"})
        if "BROKEN" in body["prompt"]:
            return httpx.Response(502, text="bad gateway")
        if req.url.host == "api.fireworks.example":
            return httpx.Response(200, content=png, headers={"content-type": "image/png"})
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]})

    t = httpx.MockTransport(handler)
    ctx.settings.cbg_image_burst = 100  # this test makes many images
    for provider, base in (("fireworks", "https://api.fireworks.example/inference/v1"),
                           ("together", "https://api.together.example/v1"),
                           ("openai", "https://images.internal.example/v1")):
        s = make_settings(cbg_image_provider=provider, cbg_image_base_url=base, cbg_image_api_key="sk-image-secret",
                          cbg_image_models="cbg-image=acme/flux-dev,cbg-image-fast=acme/flux-schnell")
        ctx.images = images.make_images(s, transport=t)
        ctx.settings.cbg_image_models = s.cbg_image_models
        ctx.settings.__dict__.pop("image_models", None)
        r = await gen(sc, size="1024x1536")
        assert r.status_code == 200, (provider, r.text)
        assert png_of(r.json()["data"][0]["b64_json"]).size == (32, 32)
        req = seen[-1]
        sent = json.loads(req.content)
        assert req.headers["authorization"] == "Bearer sk-image-secret"
        if provider == "fireworks":
            assert str(req.url) == f"{base}/workflows/acme/flux-dev/text_to_image" and sent["aspect_ratio"] == "2:3"
        elif provider == "together":
            assert (sent["width"], sent["height"], sent["response_format"]) == (1024, 1536, "base64")
        else:
            assert sent["size"] == "1024x1536" and sent["response_format"] == "b64_json"
        assert "sk-image-secret" not in r.text and "acme" not in r.text
        r = await gen(sc, prompt="REFUSE this")
        assert r.status_code == 422
        n = len(seen)
        r = await gen(sc, prompt="BROKEN this")
        assert r.status_code == 503 and len(seen) == n + 2  # one retry on 5xx


async def test_entity_image_from_canon(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(
        char_patch={"description": "A ferrywoman who fears deep water. She never learned to swim."}))
    r = await sc.call("POST", "/api/v1/images/entity", json={
        "project_id": sc.project_id, "entity_type": "character", "entity_id": MARA})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["prompt"].startswith('Painterly. Character portrait of "Mara". A ferrywoman who fears deep water.')
    assert body["prompt"].endswith("No text, no lettering, no watermark.")
    assert "She never learned" not in body["prompt"]  # first sentence only, as Branch does
    assert ctx.images.calls[-1]["prompt_sha256"] == hashlib.sha256(body["prompt"].encode()).hexdigest()
    assert (body["mime_type"], body["generator"], body["style"], body["slot"]) == ("image/png", "provider", "Painterly",
                                                                                  "image")
    assert ctx.images.calls[-1]["width"] == 1024 and ctx.images.calls[-1]["height"] == 1024  # square for characters
    assert body["byte_size"] == len(base64.b64decode(body["image_b64"]))
    # World map: Parchment map style, wide, places from the world's locations.
    r = await sc.call("POST", "/api/v1/images/entity", json={
        "project_id": sc.project_id, "entity_type": "world", "entity_id": WORLD, "slot": "map"})
    m = r.json()
    assert m["style"] == "Parchment map" and m["slot"] == "map" and "Map of the world" in m["prompt"]
    # The writer's edited prompt is used as is; unknown records and excluded projects are refused.
    r = await sc.call("POST", "/api/v1/images/entity", json={
        "project_id": sc.project_id, "entity_type": "character", "entity_id": MARA, "writer_prompt": "Mara at dusk."})
    assert r.json()["prompt"] == "Mara at dusk."
    r = await sc.call("POST", "/api/v1/images/entity", json={
        "project_id": sc.project_id, "entity_type": "character", "entity_id": "char_nobody"})
    assert r.status_code == 404
    await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_index": False})
    r = await sc.call("POST", "/api/v1/images/entity", json={
        "project_id": sc.project_id, "entity_type": "character", "entity_id": MARA})
    assert r.status_code == 409 and r.json()["code"] == "ai_excluded"
    assert promptcraft.default_style("faction", None) == "Heraldic"


async def test_entitlement_kill_switch_and_fair_use(client, desktop_http, ctx):
    uid, _, sc = await desktop_user(client, desktop_http, ctx)
    for _ in range(ctx.settings.cbg_image_burst):
        assert (await gen(sc)).status_code == 200
    r = await gen(sc)
    assert r.status_code == 429 and r.json()["retry_after"] == 60 and set(r.json()) == {"code", "message", "retry_after"}
    ctx.settings.cbg_images_enabled = False
    assert (await gen(sc)).status_code == 503
    ctx.settings.cbg_images_enabled = True
    u = await get_user(ctx, uid)
    async with ctx.sessionmaker() as s:
        await admin.change_status(ctx, s, Actor(None, "cli:pytest", "super_admin"), user_id=u.id, action="pause",
                                  reason="pytest staff reason", expected_version=u.version, meta=RequestMeta())
    r = await gen(sc)
    assert r.status_code == 403 and r.json()["code"] == "paused"


def test_clean_png_rejects_garbage():
    import pytest

    with pytest.raises(images.ImageRefused):
        images.clean_png(b"not an image")


import pytest  # noqa: E402

from tests.conftest import ADMIN, API  # noqa: E402
from tests.helpers import csrf, make_staff, staff_login  # noqa: E402


@pytest.mark.parametrize(("state", "gen_code", "read_code"), [
    ("entitled", 200, 200), ("pause", 403, 200), ("revoke", 403, 403), ("app_ai_off", 503, 503)])
async def test_studio_entitlement_matrix(app, client, desktop_http, ctx, owner_engine, state, gen_code, read_code):
    from sqlalchemy import text

    from tests.conftest import make_client

    uid, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    if state == "pause":
        u = await get_user(ctx, uid)
        async with ctx.sessionmaker() as s:
            await admin.change_status(ctx, s, Actor(None, "cli:pytest", "super_admin"), user_id=u.id, action="pause",
                                      reason="pytest staff reason", expected_version=u.version, meta=RequestMeta())
    elif state == "revoke":
        async with make_client(app, ADMIN, ADMIN) as a:
            await staff_login(a, ctx, await make_staff(ctx, "support"))
            detail = (await a.get(f"/admin/v1/users/{uid}")).json()
            r = await a.post(f"/admin/v1/users/{uid}/devices/{detail['devices'][0]['id']}/revoke",
                             json={"reason": "pytest staff reason", "expected_version": detail["version"]},
                             headers=csrf(a))
            assert r.status_code == 200
    elif state == "app_ai_off":
        async with owner_engine.begin() as c:
            await c.execute(text("UPDATE app_registry SET ai_enabled = false WHERE app_id = 'branch'"))
    pid = sc.project_id
    gens = [
        ("POST", "/api/v1/audio/speech", {"model": "cbg-voice", "input": "Hi.", "voice": "af_heart"}),
        ("POST", "/api/v1/ai/openai/v1/audio/speech", {"model": "cbg-voice", "input": "Hi.", "voice": "af_heart"}),
        ("POST", "/api/v1/audio/script", {"project_id": pid, "scene_id": "mscene_1796181406775_wym72plwm5n"}),
        ("GET", "/api/v1/audio/voices", None),
        ("POST", "/api/v1/images/generations", {"model": "cbg-image", "prompt": "Fog."}),
        ("POST", "/api/v1/ai/openai/v1/images/generations", {"model": "cbg-image", "prompt": "Fog."}),
        ("POST", "/api/v1/images/entity", {"project_id": pid, "entity_type": "character", "entity_id": MARA}),
        ("POST", "/api/v1/ai/audits", {"project_id": pid}),
    ]
    reads = [("GET", f"/api/v1/ai/results?project_id={pid}", None), ("GET", f"/api/v1/ai/audits?project_id={pid}", None)]
    for method, path, body in gens:
        r = await sc.call(method, path, json=body)
        want = 202 if path == "/api/v1/ai/audits" and gen_code == 200 else gen_code
        assert r.status_code == want, (state, path, r.text)
    for method, path, body in reads:
        assert (await sc.call(method, path, json=body)).status_code == read_code, (state, path)
    async with make_client(app, API, None) as anon:
        for method, path, body in gens[:2] + reads[:1]:
            assert (await anon.request(method, path, json=body)).status_code == 401
