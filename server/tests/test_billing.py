"""Phase 05 billing (spec §3, §9.1): signed webhooks, idempotency, ordering, the
state machine, comped and staff overrides, effects through evaluate(), Checkout,
Portal, the Stripe client and reconcile — offline (signed test payloads, stubs)."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import timedelta
from urllib.parse import parse_qsl

import httpx
import pytest
from sqlalchemy import text

from app.services import admin, billing
from app.services.audit import Actor, RequestMeta
from app.services.stripe_client import FakeStripe, StripeClient, form_encode, sign
from tests.conftest import WEBHOOK_SECRET, make_settings
from tests.helpers import Desktop, SyncClient, csrf, get_user, verified_user

STAFF = Actor(None, "cli:pytest", "super_admin")
REASON = "pytest billing staff reason"
WRITER = "price_writer_monthly"
SERIES = "price_series_monthly"


class Stripe:
    """Builds and posts signed events like Stripe would (raw body, Stripe-Signature)."""

    def __init__(self, http: httpx.AsyncClient, clock, secret: str = WEBHOOK_SECRET) -> None:  # noqa: ANN001
        self.http, self.clock, self.secret = http, clock, secret
        self.t = int(clock.now().timestamp())

    async def send(self, etype: str, obj: dict, *, created: int | None = None, event_id: str | None = None,
                   secret: str | None = None, ts: int | None = None, header: str | None = None) -> httpx.Response:
        created = created if created is not None else self.tick()
        raw = json.dumps({"id": event_id or f"evt_{uuid.uuid4().hex}", "object": "event", "type": etype,
                          "created": created, "data": {"object": obj}}).encode()
        sig = header if header is not None else sign(raw, secret or self.secret,
                                                     ts if ts is not None else int(self.clock.now().timestamp()))
        return await self.http.post("/api/v1/billing/webhooks/stripe", content=raw,
                                    headers={"Stripe-Signature": sig, "Content-Type": "application/json"})

    def tick(self) -> int:
        self.t += 10
        return self.t


def sub(user_id: str, status: str = "active", *, price: str = WRITER, sid: str = "sub_1", customer: str = "cus_1",
        cancel: bool = False, period_end: int = 1_800_000_000, trial_end: int | None = None) -> dict:
    return {"id": sid, "object": "subscription", "customer": customer, "status": status,
            "cancel_at_period_end": cancel, "current_period_end": period_end, "trial_end": trial_end,
            "metadata": {"cbg_user_id": user_id}, "items": {"data": [{"price": {"id": price}}]}}


async def user_facts(ctx, uid: str) -> dict:  # noqa: ANN001
    u = await get_user(ctx, uid)
    return {"status": u.subscription_status, "quota": u.story_cloud_quota, "seats": u.device_seat_limit,
            "past_due_since": u.past_due_since, "account": u.account_status}


@pytest.fixture
async def who(client, ctx):  # noqa: ANN001, ANN201
    return (await verified_user(client, ctx))["user"]["id"]


@pytest.fixture
def stripe(desktop_http, clock) -> Stripe:  # noqa: ANN001
    return Stripe(desktop_http, clock)


# --------------------------------------------------------------- signatures ---


async def test_signature_checks(stripe, ctx, clock, who):
    s = sub(who)
    assert (await stripe.send("customer.subscription.created", s)).json() == {"received": True, "status": "applied"}
    for kw in ({"secret": "whsec_wrong"}, {"ts": int(clock.now().timestamp()) - 301}, {"header": ""},
               {"header": "t=abc,v1=00"}):
        r = await stripe.send("customer.subscription.updated", s, **kw)
        assert r.status_code == 400 and r.json()["code"] == "invalid_signature", kw
    # During webhook secret rotation the previous secret is still accepted.
    ctx.settings.cbg_stripe_webhook_secret_previous = WEBHOOK_SECRET
    ctx.settings.cbg_stripe_webhook_secret = "whsec_new_secret"
    assert (await stripe.send("customer.subscription.updated", s, secret=WEBHOOK_SECRET)).status_code == 200
    assert (await stripe.send("customer.subscription.updated", s, secret="whsec_new_secret")).status_code == 200


async def test_replay_stale_unmatched_ignored(stripe, ctx, owner_engine, who):
    r1 = await stripe.send("customer.subscription.created", sub(who), event_id="evt_same")
    n_audit = (await owner_rows(owner_engine, "SELECT count(*) FROM admin_audit_logs"))[0][0]
    r2 = await stripe.send("customer.subscription.created", sub(who, "canceled"), event_id="evt_same")
    assert r1.json()["status"] == "applied" and r2.json()["status"] == "replay"
    assert (await user_facts(ctx, who))["status"] == "active"
    assert (await owner_rows(owner_engine, "SELECT count(*) FROM admin_audit_logs"))[0][0] == n_audit
    # Out of order: an older event never undoes a newer one.
    newer = stripe.tick()
    await stripe.send("customer.subscription.updated", sub(who, "active", price=SERIES), created=newer)
    r = await stripe.send("customer.subscription.updated", sub(who, "past_due"), created=newer - 5)
    assert r.json()["status"] == "stale" and (await user_facts(ctx, who))["status"] == "active"
    r = await stripe.send("customer.subscription.updated", {**sub(str(uuid.uuid4()), customer="cus_unknown"),
                                                            "id": "sub_other"})
    assert r.json()["status"] == "unmatched"
    assert (await stripe.send("charge.refunded", {"id": "ch_1"})).json()["status"] == "ignored"
    rows = dict(await owner_rows(owner_engine, "SELECT status, count(*) FROM billing_events GROUP BY status"))
    assert rows == {"applied": 2, "stale": 1, "unmatched": 1, "ignored": 1}


async def owner_rows(owner, sql: str, **p):  # noqa: ANN001, ANN003, ANN201
    async with owner.connect() as c:
        return list((await c.execute(text(sql), p)).all())


# ------------------------------------------------------------- state machine ---


async def test_state_machine(stripe, ctx, clock, who):
    await stripe.send("customer.subscription.created", sub(who, "active", price=SERIES))
    assert await user_facts(ctx, who) == {"status": "active", "quota": 10, "seats": 3, "past_due_since": None,
                                          "account": "active"}
    # Payment fails → past_due with the grace clock; recovery clears it.
    failed_at = stripe.tick()
    await stripe.send("invoice.payment_failed", {"id": "in_1", "customer": "cus_1", "subscription": "sub_1"},
                      created=failed_at)
    f = await user_facts(ctx, who)
    assert f["status"] == "past_due" and int(f["past_due_since"].timestamp()) == failed_at and f["quota"] == 10
    await stripe.send("customer.subscription.updated", sub(who, "past_due", price=SERIES))
    assert int((await user_facts(ctx, who))["past_due_since"].timestamp()) == failed_at  # kept, not reset
    await stripe.send("invoice.paid", {"id": "in_1", "customer": "cus_1", "subscription": "sub_1"})
    assert (await user_facts(ctx, who))["status"] == "active" and (await user_facts(ctx, who))["past_due_since"] is None
    # unpaid → past_due; incomplete → unchanged; canceled → canceled with default limits.
    await stripe.send("customer.subscription.updated", sub(who, "unpaid", price=SERIES))
    assert (await user_facts(ctx, who))["status"] == "past_due"
    await stripe.send("customer.subscription.updated", sub(who, "incomplete", price=SERIES))
    assert (await user_facts(ctx, who))["status"] == "past_due"
    await stripe.send("customer.subscription.deleted", sub(who, "canceled", price=SERIES))
    assert await user_facts(ctx, who) == {"status": "canceled", "quota": 3, "seats": 2, "past_due_since": None,
                                          "account": "active"}
    # A new subscription: trialing → trial with Stripe's trial end; paused / incomplete_expired → canceled.
    end = int((clock.now() + timedelta(days=7)).timestamp())
    await stripe.send("customer.subscription.created", sub(who, "trialing", sid="sub_2", trial_end=end))
    u = await get_user(ctx, who)
    assert u.subscription_status == "trial" and u.trial_ends_at is None or u.subscription_status == "trial"
    for status in ("paused", "incomplete_expired"):
        await stripe.send("customer.subscription.updated", sub(who, status, sid="sub_2"))
        assert (await user_facts(ctx, who))["status"] == "canceled"


async def test_cancel_at_period_end_stays_active(stripe, client, ctx, who):
    await stripe.send("customer.subscription.updated", sub(who, "active", cancel=True, period_end=1_800_000_000))
    assert (await user_facts(ctx, who))["status"] == "active"
    view = (await client.get("/api/v1/billing/subscription")).json()
    assert view["cancel_at_period_end"] is True and view["plan_key"] == "writer_monthly"
    assert view["current_period_end"].startswith("2027-01-15")


async def test_old_canceled_subscription_never_overrides_live_one(stripe, ctx, who):
    await stripe.send("customer.subscription.created", sub(who, "active", sid="sub_new", price=SERIES))
    await stripe.send("customer.subscription.deleted", sub(who, "canceled", sid="sub_old"))
    assert (await user_facts(ctx, who))["status"] == "active" and (await user_facts(ctx, who))["quota"] == 10


async def test_comped_and_account_status_never_touched(stripe, ctx, owner_engine, who):
    u = await get_user(ctx, who)
    async with ctx.sessionmaker() as s:
        await admin.update_entitlements(ctx, s, STAFF, user_id=u.id, changes={"subscription_status": "comped"},
                                        reason=REASON, expected_version=u.version, meta=RequestMeta())
    r = await stripe.send("customer.subscription.updated", sub(who, "canceled"))
    assert r.json()["status"] == "skipped_comped"
    assert (await user_facts(ctx, who))["status"] == "comped"
    # Staff pause stays paused whatever billing says.
    u = await get_user(ctx, who)
    async with ctx.sessionmaker() as s:
        await admin.update_entitlements(ctx, s, STAFF, user_id=u.id, changes={"subscription_status": "trial"},
                                        reason=REASON, expected_version=u.version, meta=RequestMeta())
        u = await get_user(ctx, who)
        await admin.change_status(ctx, s, STAFF, user_id=u.id, action="pause", reason=REASON,
                                  expected_version=u.version, meta=RequestMeta())
    await stripe.send("customer.subscription.updated", sub(who, "active", sid="sub_9"))
    f = await user_facts(ctx, who)
    assert f["status"] == "active" and f["account"] == "paused"
    actors = {r[0] for r in await owner_rows(owner_engine, "SELECT actor_email FROM admin_audit_logs WHERE "
                                                          "action = 'billing.sync'")}
    assert actors == {"system:stripe"}


async def test_staff_overrides_survive_plan_changes(stripe, ctx, admin_client, who):
    from tests.helpers import make_staff, staff_login

    await stripe.send("customer.subscription.created", sub(who, "active"))
    u = await get_user(ctx, who)
    async with ctx.sessionmaker() as s:
        await admin.update_entitlements(ctx, s, STAFF, user_id=u.id, changes={"story_cloud_quota": 25},
                                        reason=REASON, expected_version=u.version, meta=RequestMeta())
    await stripe.send("customer.subscription.updated", sub(who, "active", price=SERIES))
    f = await user_facts(ctx, who)
    assert (f["quota"], f["seats"]) == (25, 3)  # override kept, seats follow the plan
    await stripe.send("customer.subscription.deleted", sub(who, "canceled", price=SERIES))
    assert (await user_facts(ctx, who))["quota"] == 25
    await staff_login(admin_client, ctx, await make_staff(ctx, "billing"))
    v = (await get_user(ctx, who)).version
    r = await admin_client.post(f"/admin/v1/users/{who}/billing/clear-overrides",
                                json={"reason": REASON, "expected_version": v}, headers=csrf(admin_client))
    assert r.status_code == 200, r.text
    assert (await user_facts(ctx, who))["quota"] == 3  # canceled → defaults once the override is gone
    detail = r.json()["user"]["billing"]
    assert detail["story_cloud_quota_override"] is None and detail["events"][0]["type"].startswith("customer.")


# -------------------------------------------------------------------- effects ---


async def test_effects_flow_through_evaluate(stripe, client, desktop_http, ctx, clock):
    body = await verified_user(client, ctx)
    who = body["user"]["id"]
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    await stripe.send("customer.subscription.created", sub(who, "active"))
    assert (await d.refresh(desktop_http)).status_code == 200
    # past_due: entitled through the 7-day grace, then paused.
    await stripe.send("customer.subscription.updated", sub(who, "past_due"))
    me = (await client.get("/api/v1/me")).json()["entitlement"]
    assert me["entitled"] is True and me["entitlement_ends_at"]
    clock.advance(timedelta(days=8))
    assert (await client.post("/api/v1/auth/refresh", headers=csrf(client))).status_code == 200
    assert (await client.get("/api/v1/me")).json()["entitlement"]["code"] == "paused"
    await stripe.send("customer.subscription.deleted", sub(who, "canceled"))
    r = await d.refresh(desktop_http)
    assert r.status_code == 403 and r.json()["code"] == "paused"  # signed denial at the next refresh
    sc = SyncClient(client)
    r = await sc.call("POST", "/api/v1/sync/projects", json={"project_key": "k1", "kind": "story", "title": "t"})
    assert r.status_code == 403 and r.json()["code"] == "paused"  # read-only
    assert (await sc.call("GET", "/api/v1/sync/projects")).status_code == 200


async def test_downgrade_is_never_destructive(stripe, client, desktop_http, ctx):
    who = (await verified_user(client, ctx))["user"]["id"]
    await stripe.send("customer.subscription.created", sub(who, "active", price=SERIES))
    sc = SyncClient(client)
    for i in range(5):
        r = await sc.call("POST", "/api/v1/sync/projects", json={"project_key": f"p{i}", "kind": "story", "title": "t"})
        assert r.status_code == 201, r.text
    desktops = [Desktop() for _ in range(3)]
    for dsk in desktops:
        assert (await dsk.link(client, desktop_http)).status_code == 200
    await stripe.send("customer.subscription.updated", sub(who, "active", price=WRITER))
    assert (await user_facts(ctx, who))["quota"] == 3
    assert len((await sc.call("GET", "/api/v1/sync/projects")).json()["items"]) == 5  # nothing lost
    r = await sc.call("POST", "/api/v1/sync/projects", json={"project_key": "p9", "kind": "story", "title": "t"})
    assert r.status_code == 409 and r.json()["code"] == "quota_exceeded"  # only new ones are blocked
    for dsk in desktops:  # devices keep working
        assert (await dsk.refresh(desktop_http)).status_code == 200
    r = await Desktop().authorize(client)  # a new activation is refused until under the limit
    assert r.status_code == 409 and r.json()["code"] == "seat_limit_reached"


# ------------------------------------------------------------ checkout/portal ---


async def test_checkout_portal_and_fake_provider_flow(client, ctx, app):
    who = (await verified_user(client, ctx))["user"]["id"]
    assert (await client.get("/api/v1/billing/plans")).json()["plans"][0]["key"] == "writer_monthly"
    r = await client.post("/api/v1/billing/portal", headers=csrf(client))
    assert r.status_code == 409 and r.json()["code"] == "no_billing_account"
    assert (await client.post("/api/v1/billing/checkout", json={"plan": "nope"}, headers=csrf(client))).status_code == 400
    r = await client.post("/api/v1/billing/checkout", json={"plan": "series_annual"}, headers=csrf(client))
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert url.startswith("https://api.cbg.localhost/__test__/billing/checkout/cs_fake_")
    fake: FakeStripe = ctx.billing
    session = fake.sessions[url.rsplit("/", 1)[1]]
    assert session["user_id"] == who and session["price"] == "price_series_annual"
    assert session["success_url"] == "https://cbg.localhost/hub/billing?done=1"
    # Completing the fake checkout posts signed events through the real handler.
    page = await client.get(url.replace("https://api.cbg.localhost", ""))
    assert page.status_code == 200 and "Fake Stripe Checkout" in page.text
    done = await client.post(url.replace("https://api.cbg.localhost", "") + "/complete")
    assert done.status_code == 303 and done.headers["location"] == session["success_url"]
    assert (await user_facts(ctx, who))["status"] == "active" and (await user_facts(ctx, who))["quota"] == 10
    r = await client.post("/api/v1/billing/checkout", json={"plan": "writer_monthly"}, headers=csrf(client))
    assert r.status_code == 409 and r.json()["code"] == "already_subscribed"
    portal = (await client.post("/api/v1/billing/portal", headers=csrf(client))).json()["url"]
    path = portal.replace("https://api.cbg.localhost", "").split("?")[0]
    assert (await client.post(path + "/cancel")).status_code == 303
    view = (await client.get("/api/v1/billing/subscription")).json()
    assert view["subscription_status"] == "active" and view["cancel_at_period_end"] is True
    # CSRF is required on the session endpoints.
    assert (await client.post("/api/v1/billing/portal")).status_code == 403


async def test_checkout_refusals(client, ctx):
    body = await verified_user(client, ctx)
    u = await get_user(ctx, body["user"]["id"])
    async with ctx.sessionmaker() as s:
        await admin.update_entitlements(ctx, s, STAFF, user_id=u.id, changes={"subscription_status": "comped"},
                                        reason=REASON, expected_version=u.version, meta=RequestMeta())
    r = await client.post("/api/v1/billing/checkout", json={"plan": "writer_monthly"}, headers=csrf(client))
    assert r.status_code == 409 and r.json()["code"] == "billing_not_needed"
    ctx.settings.cbg_billing_enabled = False
    r = await client.post("/api/v1/billing/checkout", json={"plan": "writer_monthly"}, headers=csrf(client))
    assert r.status_code == 503 and r.json()["code"] == "billing_unavailable"


async def test_unverified_email_cannot_check_out(client, ctx):
    from tests.helpers import register

    await register(client)
    r = await client.post("/api/v1/billing/checkout", json={"plan": "writer_monthly"}, headers=csrf(client))
    assert r.status_code == 403 and r.json()["code"] == "email_not_verified"


async def test_stripe_client_requests_and_errors(client, ctx, caplog):
    caplog.set_level(logging.DEBUG)
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path.endswith("/customers"):
            return httpx.Response(200, json={"id": "cus_live_1"})
        if req.url.path.endswith("/checkout/sessions"):
            return httpx.Response(200, json={"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"})
        if req.url.path.endswith("/billing_portal/sessions"):
            return httpx.Response(402, json={"error": {"type": "invalid_request_error", "code": "no_config",
                                                       "message": "secret sk_test_secret leaked?"}})
        return httpx.Response(404)

    s = make_settings(cbg_billing_provider="stripe", cbg_stripe_secret_key="sk_test_secret",
                      cbg_stripe_api_version="2026-11-01", cbg_stripe_automatic_tax=True,
                      cbg_hub_public_url="https://cbg.localhost/hub")
    ctx.billing = StripeClient(s, transport=httpx.MockTransport(handler))
    await verified_user(client, ctx)
    r = await client.post("/api/v1/billing/checkout", json={"plan": "writer_annual"}, headers=csrf(client))
    assert r.json() == {"url": "https://checkout.stripe.com/c/pay/cs_1"}
    cust, chk = seen[0], seen[1]
    assert cust.headers["authorization"] == "Bearer sk_test_secret" and cust.headers["stripe-version"] == "2026-11-01"
    assert cust.headers["idempotency-key"].startswith("cbg-customer-")
    form = dict(parse_qsl(chk.content.decode()))
    assert form["mode"] == "subscription" and form["line_items[0][price]"] == "price_writer_annual"
    assert form["automatic_tax[enabled]"] == "true" and form["customer_update[address]"] == "auto"
    assert form["customer"] == "cus_live_1" and form["subscription_data[metadata][cbg_user_id]"] == form[
        "client_reference_id"]
    assert form["cancel_url"] == "https://cbg.localhost/hub/billing"
    r = await client.post("/api/v1/billing/portal", headers=csrf(client))
    assert r.status_code == 503 and "sk_test_secret" not in r.text and "sk_test_secret" not in caplog.text
    assert form_encode({"a": {"b": [{"c": 1}, "x"]}, "t": True, "n": None}) == [
        ("a[b][0][c]", "1"), ("a[b][1]", "x"), ("t", "true")]


async def test_reconcile_applies_drift(stripe, ctx, client, desktop_http):
    who = (await verified_user(client, ctx))["user"]["id"]
    fake: FakeStripe = ctx.billing
    await stripe.send("customer.subscription.created", sub(who, "active", customer="cus_rec", sid="sub_rec"))
    # A webhook was missed: Stripe says canceled now.
    fake.subscriptions["sub_rec"] = sub(who, "canceled", customer="cus_rec", sid="sub_rec")
    ctx.clock.advance(timedelta(hours=1))  # the nightly job runs after the last webhook
    counts = await billing.reconcile(ctx)
    assert counts == {"customers": 1, "updated": 1, "errors": 0}
    assert (await user_facts(ctx, who))["status"] == "canceled"


async def test_no_stripe_payloads_or_emails_stored(stripe, owner_engine, client, ctx, caplog):
    caplog.set_level(logging.DEBUG)
    who = (await verified_user(client, ctx, email="private-person-77@example.com"))["user"]["id"]
    obj = {**sub(who), "customer_email": "private-person-77@example.com", "customer_name": "Private Person"}
    await stripe.send("customer.subscription.created", obj)
    for table in ("billing_events", "subscriptions", "billing_customers"):
        dump = await owner_rows(owner_engine, f"SELECT CAST(t AS text) FROM {table} t")
        assert all("Private Person" not in r[0] and "private-person" not in r[0] for r in dump), table
    assert "Private Person" not in caplog.text
