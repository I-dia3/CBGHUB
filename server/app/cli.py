"""Ops CLI (staff management is CLI-only in Phase 01, D11).

    python -m app.cli gen-secrets
    python -m app.cli create-super-admin --email ops@createbegreat.com --name "Ops"
    python -m app.cli create-staff --email s@createbegreat.com --name "Sue" --role support --reason "..."
    python -m app.cli disable-staff --email s@createbegreat.com --reason "..."
    python -m app.cli set-role --email s@createbegreat.com --role billing --reason "..."
    python -m app.cli verify-audit-chain
    python -m app.cli gc-vault [--dry-run]        # revision retention + unreferenced blob sweep (D-P8)
    python -m app.cli rewrap-keys                 # re-wrap envelopes under CBG_KEK/CBG_KEK_ID
    python -m app.cli check-config                # settings + reachability of every dependency (no secrets printed)
    python -m app.cli smoke --site https://createbegreat.com --api https://api.createbegreat.com
        [--email smoke@… --password-stdin [--tts-benchmark] [--image]]
    python -m app.cli billing-reconcile           # nightly: compare billing customers with Stripe

Every mutation is audited with ``actor_email = 'cli:<os user>'``.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import os
import secrets
import sys

from app.config import Settings
from app.errors import ApiError
from app.security.passwords import MIN_PASSWORD_LENGTH
from app.services import admin, audit
from app.services.audit import Actor


def _actor() -> Actor:
    try:
        name = getpass.getuser()
    except Exception:  # noqa: BLE001
        name = "unknown"
    return Actor.cli(name)


def _read_password(args: argparse.Namespace) -> str:
    if args.password_stdin:
        pw = sys.stdin.readline().rstrip("\n")
    else:
        pw = getpass.getpass("Password: ")
        if getpass.getpass("Repeat password: ") != pw:
            raise SystemExit("passwords do not match")
    if len(pw) < MIN_PASSWORD_LENGTH:
        raise SystemExit(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    return pw


def _reason(args: argparse.Namespace, default: str | None = None) -> str:
    reason = (args.reason or default or "").strip()
    if len(reason) < 10:
        raise SystemExit("--reason must be at least 10 characters")
    return reason


async def _with_ctx(fn):  # noqa: ANN001, ANN202
    from app.main import build_context

    ctx = build_context(Settings())
    try:
        async with ctx.sessionmaker() as session:
            return await fn(ctx, session)
    finally:
        await ctx.engine.dispose()


def cmd_gen_secrets(_: argparse.Namespace) -> int:
    def key() -> str:
        return base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()

    print(f"CBG_LICENSE_SIGNING_KEY={key()}")
    print(f"CBG_KEK={key()}")
    print(f"CBG_STAFF_TOTP_KEY={key()}")
    print(f"CBG_JWT_SECRET_CUSTOMER={secrets.token_urlsafe(48)}")
    print(f"CBG_STAMP_AUTHORITY_KEY={key()}")
    print(f"CBG_JWT_SECRET_DEVICE={secrets.token_urlsafe(48)}")
    return 0


def _create(role: str, default_reason: str):  # noqa: ANN202
    def run(args: argparse.Namespace) -> int:
        reason = _reason(args, default_reason)
        password = _read_password(args)

        async def go(ctx, session):  # noqa: ANN001, ANN202
            return await admin.create_staff(
                ctx,
                session,
                _actor(),
                email=args.email,
                display_name=args.name,
                password=password,
                role=args.role if role == "*" else role,
                with_totp=not args.no_totp,
                reason=reason,
            )

        new = asyncio.run(_with_ctx(go))
        print(f"created {new.staff.role} {new.staff.email} ({new.staff.id})")
        if new.provisioning_uri:
            print("Scan into an authenticator app (shown once):")
            print(new.provisioning_uri)
        return 0

    return run


def cmd_disable(args: argparse.Namespace) -> int:
    reason = _reason(args)
    asyncio.run(_with_ctx(lambda ctx, s: admin.disable_staff(ctx, s, _actor(), email=args.email, reason=reason)))
    print(f"disabled {args.email}")
    return 0


def cmd_set_role(args: argparse.Namespace) -> int:
    reason = _reason(args)
    asyncio.run(
        _with_ctx(lambda ctx, s: admin.change_staff_role(ctx, s, _actor(), email=args.email, role=args.role, reason=reason))
    )
    print(f"{args.email} is now {args.role}")
    return 0


def cmd_verify(_: argparse.Namespace) -> int:
    report = asyncio.run(_with_ctx(lambda _ctx, s: audit.verify_chain(s)))
    if report.ok:
        print(f"audit chain OK ({report.checked} entries, head {report.head_hash})")
        return 0
    print(f"audit chain BROKEN at id={report.first_broken_id}: {report.problem} (verified {report.checked} before it)")
    return 2


def cmd_gc(args: argparse.Namespace) -> int:
    from app.services.vault_ops import gc_vault

    r = asyncio.run(_with_ctx(lambda ctx, s: gc_vault(ctx, s, actor=_actor(), dry_run=args.dry_run)))
    label = "would delete" if r.dry_run else "deleted"
    print(
        f"{label}: {r.revisions_deleted} revisions, {r.projects_purged} purged projects, "
        f"{r.blobs_deleted} blobs ({r.bytes_freed} bytes)"
    )
    return 0


def cmd_rewrap(_: argparse.Namespace) -> int:
    from app.services.vault_ops import rewrap_keys

    counts = asyncio.run(_with_ctx(lambda ctx, s: rewrap_keys(ctx, s, actor=_actor())))
    print(f"re-wrapped {counts['vault_keys']} vault keys and {counts['stamp_keys']} stamp keys")
    return 0


def cmd_check_config(_: argparse.Namespace) -> int:
    from app.ops import checks

    async def go(ctx, session):  # noqa: ANN001, ANN202
        return await checks.run(ctx)

    results = asyncio.run(_with_ctx(go))
    print(checks.render(results))
    return 1 if any(c.result == checks.FAIL for c in results) else 0


def cmd_smoke(args: argparse.Namespace) -> int:
    from app.ops import smoke

    password = sys.stdin.readline().rstrip("\n") if args.password_stdin else None
    report = asyncio.run(smoke.run(args.site, args.api, email=args.email, password=password,
                                   tts=args.tts_benchmark, image=args.image))
    print(report.render())
    return 0 if report.ok else 1


def cmd_vault_check(_: argparse.Namespace) -> int:
    """Decrypt one stored vault blob with the configured keys and verify its hash (restore drill)."""
    import hashlib

    from sqlalchemy import func, select

    from app.db.models import Blob
    from app.services import vault

    async def go(ctx, session):  # noqa: ANN001, ANN202
        row = await session.scalar(select(Blob).order_by(func.random()).limit(1))
        if row is None:
            return "no blobs to check"
        data = await vault.get_blob(ctx, session, row.user_id, row.content_hash)
        if hashlib.sha256(data).digest() != row.content_hash:
            raise SystemExit("vault-check: content hash mismatch")
        return f"vault-check: OK ({len(data)} bytes decrypted and verified)"

    print(asyncio.run(_with_ctx(go)))
    return 0


def cmd_billing_reconcile(_: argparse.Namespace) -> int:
    from app.services import billing

    counts = asyncio.run(_with_ctx(lambda ctx, s: billing.reconcile(ctx)))
    print(f"billing reconcile: {counts['customers']} customers, {counts['updated']} updated, {counts['errors']} errors")
    return 1 if counts["errors"] else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("gen-secrets", help="print fresh secrets for .env").set_defaults(fn=cmd_gen_secrets)

    for name, role, default_reason in (
        ("create-super-admin", "super_admin", "Provision super_admin via CLI"),
        ("create-staff", "*", None),
    ):
        sp = sub.add_parser(name)
        sp.add_argument("--email", required=True)
        sp.add_argument("--name", required=True)
        if role == "*":
            sp.add_argument("--role", required=True, choices=["super_admin", "support", "billing"])
        sp.add_argument("--reason")
        sp.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
        sp.add_argument("--no-totp", action="store_true", help="dev/test only; refused when MFA is required")
        sp.set_defaults(fn=_create(role, default_reason))

    sp = sub.add_parser("disable-staff")
    sp.add_argument("--email", required=True)
    sp.add_argument("--reason", required=True)
    sp.set_defaults(fn=cmd_disable)

    sp = sub.add_parser("set-role")
    sp.add_argument("--email", required=True)
    sp.add_argument("--role", required=True, choices=["super_admin", "support", "billing"])
    sp.add_argument("--reason", required=True)
    sp.set_defaults(fn=cmd_set_role)

    sub.add_parser("verify-audit-chain").set_defaults(fn=cmd_verify)

    sp = sub.add_parser("gc-vault", help="apply revision retention and sweep unreferenced blobs")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(fn=cmd_gc)

    sub.add_parser("rewrap-keys", help="re-wrap key envelopes under the current KEK").set_defaults(fn=cmd_rewrap)

    sub.add_parser("check-config", help="validate settings and reach every dependency").set_defaults(fn=cmd_check_config)
    sp = sub.add_parser("smoke", help="deployment smoke test against the live hosts")
    sp.add_argument("--site", required=True, help="e.g. https://createbegreat.com")
    sp.add_argument("--api", required=True, help="e.g. https://api.createbegreat.com")
    sp.add_argument("--email", help="dedicated smoke-test account")
    sp.add_argument("--password-stdin", action="store_true")
    sp.add_argument("--tts-benchmark", action="store_true", help="Phase 04: 2 concurrent readers (first audio, real time)")
    sp.add_argument("--image", action="store_true", help="Phase 04: one live image from the ZDR provider")
    sp.set_defaults(fn=cmd_smoke)
    sub.add_parser("billing-reconcile", help="compare billing customers with Stripe").set_defaults(fn=cmd_billing_reconcile)
    sub.add_parser("vault-check", help="decrypt one vault blob and verify it (restore drill)").set_defaults(
        fn=cmd_vault_check)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except ApiError as exc:
        print(f"error: {exc.message} ({exc.code})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
