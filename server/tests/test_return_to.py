"""Allow-listed sign-in return URLs (Branch Phase 12, D2): the API decides
where the gateway may send a writer after sign-in or sign-up."""

from __future__ import annotations

import uuid

import pytest

from app.security.return_to import MAX_RETURN_TO, safe_return_to
from tests.conftest import BRANCH_ORIGIN, WEB_ORIGIN
from tests.helpers import PASSWORD, csrf, register

PROD = ["https://createbegreat.com", "https://branch.createbegreat.com"]
LOCAL = ["http://cbg.localhost:8088", "http://branch.cbg.localhost:8088"]


@pytest.mark.parametrize(
    ("value", "allowed", "expected"),
    [
        # in-app relative paths (the gateway's original rule)
        ("/hub", PROD, "/hub"),
        ("/hub/billing?x=1#plans", PROD, "/hub/billing?x=1#plans"),
        ("/auth/link?app=branch&state=abc", PROD, "/auth/link?app=branch&state=abc"),
        # allow-listed app origins, rebuilt from the allow-list entry
        ("https://branch.createbegreat.com", PROD, "https://branch.createbegreat.com/"),
        ("https://branch.createbegreat.com/", PROD, "https://branch.createbegreat.com/"),
        (
            "https://branch.createbegreat.com/?signed-in=1#story-42",
            PROD,
            "https://branch.createbegreat.com/?signed-in=1#story-42",
        ),
        ("https://BRANCH.CreateBeGreat.com/x", PROD, "https://branch.createbegreat.com/x"),
        ("https://branch.createbegreat.com:443/x", PROD, "https://branch.createbegreat.com/x"),
        ("https://createbegreat.com/hub", PROD, "https://createbegreat.com/hub"),
        # the local dev / E2E origins (explicit port)
        ("http://branch.cbg.localhost:8088/", LOCAL, "http://branch.cbg.localhost:8088/"),
        ("http://cbg.localhost:8088/hub", LOCAL, "http://cbg.localhost:8088/hub"),
    ],
)
def test_allowed(value, allowed, expected):
    assert safe_return_to(value, allowed) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        # unlisted and look-alike hosts
        "https://evil.example/",
        "https://branch.createbegreat.com.evil.example/",
        "https://evilbranch.createbegreat.com/",
        "https://admin.createbegreat.com/",
        "https://api.createbegreat.com/",
        "https://createbegreat.com.evil.example/hub",
        # user-info tricks
        "https://branch.createbegreat.com@evil.example/",
        "https://user:pw@branch.createbegreat.com/",
        "https://evil.example@branch.createbegreat.com/",
        # scheme, port and protocol mismatches
        "http://branch.createbegreat.com/",
        "https://branch.createbegreat.com:8443/",
        "https://branch.createbegreat.com:99999/",
        "ftp://branch.createbegreat.com/",
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        # scheme-relative and malformed
        "//evil.example/",
        "///evil.example/",
        "https:evil.example",
        "https:/evil.example",
        "http:/branch.createbegreat.com",
        "branch.createbegreat.com/",
        "hub",
        "?next=x",
        # characters browsers rewrite
        "/\\evil.example",
        "https://branch.createbegreat.com\\@evil.example/",
        "\\\\evil.example",
        "/\tevil.example",
        "https://branch.createbegreat.com/\n",
        " https://branch.createbegreat.com/",
        "/hub path",
        "\x00/hub",
        # too long
        "/" + "a" * MAX_RETURN_TO,
    ],
)
def test_refused(value):
    assert safe_return_to(value, PROD) is None


def test_nothing_allowed_without_a_list():
    assert safe_return_to("https://branch.createbegreat.com/", []) is None
    assert safe_return_to("/hub", []) == "/hub"


async def test_login_returns_an_allowed_branch_url(client):
    body = await register(client, email="ret-login@example.com")
    assert body["return_to"] is None
    r = await client.post(
        "/api/v1/auth/login",
        json={"email": "ret-login@example.com", "password": PASSWORD, "return_to": f"{BRANCH_ORIGIN}/?from=hub"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["return_to"] == f"{BRANCH_ORIGIN}/?from=hub"


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("/hub/billing", "/hub/billing"),
        (f"{WEB_ORIGIN}/hub", f"{WEB_ORIGIN}/hub"),
        ("https://evil.example/", None),
        (f"{BRANCH_ORIGIN}.evil.example/", None),
        ("//evil.example", None),
        (None, None),
    ],
)
async def test_login_validates_return_to(client, given, expected):
    email = f"ret-{uuid.uuid4().hex[:10]}@example.com"
    await register(client, email=email)
    payload = {"email": email, "password": PASSWORD}
    if given is not None:
        payload["return_to"] = given
    r = await client.post("/api/v1/auth/login", json=payload)
    assert r.status_code == 200, r.text
    assert r.json()["return_to"] == expected


async def test_register_validates_return_to(client):
    ok = await client.post(
        "/api/v1/auth/register",
        json={"email": "ret-reg1@example.com", "password": PASSWORD, "display_name": "R", "return_to": BRANCH_ORIGIN},
    )
    assert ok.status_code == 201 and ok.json()["return_to"] == f"{BRANCH_ORIGIN}/"
    bad = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "ret-reg2@example.com",
            "password": PASSWORD,
            "display_name": "R",
            "return_to": "https://evil.example/",
        },
    )
    # A refused destination never blocks the sign-up itself.
    assert bad.status_code == 201 and bad.json()["return_to"] is None


async def test_return_to_is_capped(client):
    await register(client, email="ret-long@example.com")
    r = await client.post(
        "/api/v1/auth/login",
        json={"email": "ret-long@example.com", "password": PASSWORD, "return_to": "/" + "a" * 3000},
    )
    assert r.status_code == 422
    assert PASSWORD not in r.text


async def test_refresh_never_carries_return_to(client):
    await register(client, email="ret-refresh@example.com")
    r = await client.post("/api/v1/auth/refresh", headers=csrf(client))
    assert r.status_code == 200, r.text
    assert r.json()["return_to"] is None
