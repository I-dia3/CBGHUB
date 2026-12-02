"""A small Stripe API client over httpx (D5-10): Customers, Checkout Sessions,
Customer Portal sessions, Subscriptions (read) and the account check. No SDK;
tests use an ``httpx.MockTransport``. Plus webhook signature helpers (v1).

Secrets never appear in errors or logs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import Settings


class BillingUnavailable(RuntimeError):
    """Stripe could not be reached or refused the call (no secret or payload in the message)."""


def form_encode(data: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Stripe's bracketed form encoding: ``a[b][0][c]=v``."""
    out: list[tuple[str, str]] = []
    for k, v in data.items():
        key = f"{prefix}[{k}]" if prefix else k
        if isinstance(v, dict):
            out += form_encode(v, key)
        elif isinstance(v, list):
            for i, item in enumerate(v):
                if isinstance(item, dict):
                    out += form_encode(item, f"{key}[{i}]")
                else:
                    out.append((f"{key}[{i}]", str(item)))
        elif isinstance(v, bool):
            out.append((key, "true" if v else "false"))
        elif v is not None:
            out.append((key, str(v)))
    return out


class StripeClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.s = settings
        headers = {"Authorization": f"Bearer {settings.cbg_stripe_secret_key}"}
        if settings.cbg_stripe_api_version:
            headers["Stripe-Version"] = settings.cbg_stripe_api_version
        self._client = httpx.AsyncClient(base_url=settings.cbg_stripe_api_base.rstrip("/") + "/", headers=headers,
                                         transport=transport, timeout=httpx.Timeout(20.0, connect=5.0))

    async def _call(self, method: str, path: str, *, data: dict[str, Any] | None = None,
                    params: dict[str, Any] | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        body = None
        if data:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(form_encode(data)).encode()
        try:
            r = await self._client.request(method, path, content=body, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise BillingUnavailable(f"stripe unreachable ({type(exc).__name__})") from None
        if r.status_code >= 400:
            code = ""
            try:
                code = r.json().get("error", {}).get("code") or r.json().get("error", {}).get("type") or ""
            except ValueError:
                pass
            raise BillingUnavailable(f"stripe {r.status_code} {code}".strip())
        return r.json()

    async def create_customer(self, user_id: uuid.UUID, email: str) -> str:
        out = await self._call("POST", "customers", data={"email": email, "metadata": {"cbg_user_id": str(user_id)}},
                               idempotency_key=f"cbg-customer-{user_id}")
        return out["id"]

    async def create_checkout(self, *, customer: str, price: str, user_id: uuid.UUID, success_url: str,
                              cancel_url: str) -> dict[str, Any]:
        data: dict[str, Any] = {
            "mode": "subscription",
            "customer": customer,
            "client_reference_id": str(user_id),
            "line_items": [{"price": price, "quantity": 1}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "metadata": {"cbg_user_id": str(user_id)},
            "subscription_data": {"metadata": {"cbg_user_id": str(user_id)}},
        }
        if self.s.cbg_stripe_automatic_tax:
            data["automatic_tax"] = {"enabled": True}
            data["customer_update"] = {"address": "auto"}
        return await self._call("POST", "checkout/sessions", data=data)

    async def create_portal(self, *, customer: str, return_url: str) -> dict[str, Any]:
        return await self._call("POST", "billing_portal/sessions", data={"customer": customer, "return_url": return_url})

    async def list_subscriptions(self, customer: str) -> list[dict[str, Any]]:
        out = await self._call("GET", "subscriptions", params={"customer": customer, "status": "all", "limit": 20})
        return list(out.get("data", []))

    async def account(self) -> dict[str, Any]:
        return await self._call("GET", "account")


@dataclass
class FakeStripe:
    """Offline stand-in for the E2E stack and tests: sessions are kept in memory and
    completed through ``/__test__/billing/*`` pages that post signed webhooks."""

    api_public_url: str
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    subscriptions: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    async def create_customer(self, user_id: uuid.UUID, email: str) -> str:
        self.calls.append("create_customer")
        return f"cus_fake_{uuid.uuid5(uuid.NAMESPACE_URL, str(user_id)).hex[:14]}"

    async def create_checkout(self, *, customer: str, price: str, user_id: uuid.UUID, success_url: str,
                              cancel_url: str) -> dict[str, Any]:
        self.calls.append("create_checkout")
        sid = f"cs_fake_{secrets.token_hex(8)}"
        self.sessions[sid] = {"customer": customer, "price": price, "user_id": str(user_id),
                              "success_url": success_url, "cancel_url": cancel_url}
        return {"id": sid, "url": f"{self.api_public_url}/__test__/billing/checkout/{sid}"}

    async def create_portal(self, *, customer: str, return_url: str) -> dict[str, Any]:
        self.calls.append("create_portal")
        return {"id": f"bps_fake_{secrets.token_hex(6)}",
                "url": f"{self.api_public_url}/__test__/billing/portal/{customer}?return={return_url}"}

    async def list_subscriptions(self, customer: str) -> list[dict[str, Any]]:
        return [s for s in self.subscriptions.values() if s["customer"] == customer]

    async def account(self) -> dict[str, Any]:
        return {"id": "acct_fake", "charges_enabled": True}


def make_stripe(settings: Settings) -> StripeClient | FakeStripe:
    if settings.cbg_billing_provider == "fake":
        return FakeStripe(settings.cbg_api_public_url.rstrip("/"))
    return StripeClient(settings)


# ------------------------------------------------------------------ signatures ---


class BadSignature(ValueError):
    pass


def sign(payload: bytes, secret: str, t: int | None = None) -> str:
    """A ``Stripe-Signature`` header for ``payload`` (tests and the fake provider)."""
    t = int(time.time()) if t is None else t
    mac = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def verify(payload: bytes, header: str | None, secrets_: list[str], now: float, tolerance: int) -> dict[str, Any]:
    """Verify a Stripe v1 signature over the RAW body, then parse. Raises BadSignature."""
    if not header or not any(secrets_):
        raise BadSignature("missing signature")
    parts: dict[str, list[str]] = {}
    for item in header.split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        t = int(parts["t"][0])
    except (KeyError, ValueError, IndexError):
        raise BadSignature("malformed signature") from None
    if abs(now - t) > tolerance:
        raise BadSignature("timestamp outside tolerance")
    signed = f"{t}.".encode() + payload
    for secret in filter(None, secrets_):
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        if any(hmac.compare_digest(expected, v) for v in parts.get("v1", [])):
            try:
                event = json.loads(payload)
            except ValueError:
                raise BadSignature("not json") from None
            if not isinstance(event, dict) or "id" not in event or "type" not in event:
                raise BadSignature("not an event")
            return event
    raise BadSignature("signature mismatch")
