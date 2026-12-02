"""Contract guards: OpenAPI snapshot, test-hook gating, nginx realm split."""

from __future__ import annotations

import pytest

from app.main import create_app
from app.openapi_export import DEFAULT, build_schema, render
from tests.conftest import API, REPO_DIR, make_client, make_settings


def test_openapi_snapshot_matches():
    """Breaking-change guard for /api/v1 and /admin/v1. If this fails after an
    intended change, run `just openapi` and review the diff."""
    assert DEFAULT.read_text(encoding="utf-8") == render(build_schema())


def test_openapi_has_no_test_hooks_and_covers_contract():
    paths = build_schema()["paths"]
    assert not any(p.startswith("/__test__") for p in paths)
    for p in (
        "/api/v1/auth/register",
        "/api/v1/auth/login",
        "/api/v1/auth/refresh",
        "/api/v1/auth/logout",
        "/api/v1/auth/password/forgot",
        "/api/v1/auth/password/reset",
        "/api/v1/auth/email/verify",
        "/api/v1/me",
        "/api/v1/device/authorize",
        "/api/v1/device/activate",
        "/api/v1/device/refresh",
        "/.well-known/cbg-license-keys.json",
        "/admin/v1/users/{user_id}/status",
        "/admin/v1/users/{user_id}/devices/{device_id}/revoke",
        "/admin/v1/users/{user_id}/entitlements",
        "/admin/v1/audit-logs",
        "/admin/v1/audit-logs/verify-chain",
    ):
        assert p in paths, p


@pytest.mark.parametrize("env", ["dev", "prod"])
async def test_test_hooks_absent_outside_test(ctx, env):
    overrides: dict[str, object] = {"cbg_env": env}
    if env == "prod":
        overrides |= {
            "cbg_license_key_id": "lic-1",
            "cbg_kek_id": "kek-1",
            "cbg_mailer": "smtp",
            "cbg_smtp_host": "smtp.invalid",
            "cbg_allowed_origins": "https://cbg.localhost",
            "cbg_admin_origin": "https://admin.cbg.localhost",
            "cbg_ai_enabled": False,  # cassette/fake AI is refused in prod
            "cbg_billing_enabled": False,  # fake Stripe is refused in prod
        }
    app = create_app(make_settings(**overrides), ctx=ctx)
    async with make_client(app, API, None) as c:
        for path in ("/__test__/clock", "/__test__/outbox"):
            assert (await c.get(path)).status_code == 404
        assert (await c.post("/__test__/reset")).status_code == 404


async def test_test_hooks_present_in_test(app):
    async with make_client(app, API, None) as c:
        assert (await c.get("/__test__/clock")).json()["now"].startswith("2027-01-01")


def _block(conf: str, location: str) -> str:
    return conf.split(f"location {location}")[1].split("}")[0]


def test_nginx_templates_split_realms():
    nginx = REPO_DIR / "infra" / "nginx"
    for api_conf in (nginx / "templates" / "api.conf.template", nginx / "host" / "api.createbegreat.com.conf"):
        text = api_conf.read_text(encoding="utf-8")
        assert "return 404" in _block(text, "/admin/"), api_conf
    for admin_conf in (nginx / "templates" / "admin.conf.template", nginx / "host" / "admin.createbegreat.com.conf"):
        text = admin_conf.read_text(encoding="utf-8")
        assert "return 404" in _block(text, "/api/"), admin_conf
        assert "X-Robots-Tag" in text and "no-store" in text
    for host_conf in (nginx / "host").glob("*createbegreat.com.conf"):
        text = host_conf.read_text(encoding="utf-8")
        assert "ssl_certificate" in text and "Strict-Transport-Security" in text, host_conf



async def test_security_log_lines_are_json_with_request_id_and_no_tokens(client):
    import json
    import logging

    from app.logging import JsonFormatter, RequestIdFilter
    from tests.helpers import csrf, register

    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    handler = Capture()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RequestIdFilter())
    logger = logging.getLogger("cbg.auth")
    logger.addHandler(handler)
    try:
        await register(client)
        old_rt = client.cookies.get("cbg_rt")
        await client.post("/api/v1/auth/refresh", headers=csrf(client))
        client.cookies.set("cbg_rt", old_rt, domain=".cbg.localhost", path="/api/v1/auth")
        r = await client.post("/api/v1/auth/refresh", headers={**csrf(client), "X-Request-ID": "req-reuse-1"})
        assert r.status_code == 401 and r.headers["x-request-id"] == "req-reuse-1"
    finally:
        logger.removeHandler(handler)
    (line,) = [entry for entry in lines if "refresh_token_reuse" in entry]
    entry = json.loads(line)
    assert entry["request_id"] == "req-reuse-1" and entry["level"] == "WARNING"
    assert old_rt not in line
