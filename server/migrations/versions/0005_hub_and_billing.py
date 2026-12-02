"""0005: Creators' Hub app catalogue, Stripe billing, staff limit overrides, device unlinks.

Billing tables hold Stripe ids, statuses and timestamps only: no payloads,
no card data, no customer names or emails (Stripe keeps those).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

APP = "cbg_app"


def _ts(name, nullable=True, default_now=False):
    kw = {"server_default": sa.func.now()} if default_now else {}
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, **kw)


def upgrade() -> None:
    op.add_column("users", sa.Column("story_cloud_quota_override", sa.Integer))
    op.add_column("users", sa.Column("device_seat_limit_override", sa.Integer))

    for col in (
        sa.Column("tagline", sa.Text, nullable=False, server_default=""),
        sa.Column("launch_url", sa.Text),
        sa.Column("icon", sa.Text),
        sa.Column("sort_order", sa.Integer, nullable=False, server_default="100"),
        sa.Column("availability", sa.Text, nullable=False, server_default="hidden"),
    ):
        op.add_column("app_registry", col)
    op.create_check_constraint(
        "ck_app_registry_availability", "app_registry", "availability IN ('live', 'coming_soon', 'hidden')"
    )
    op.execute(
        "UPDATE app_registry SET availability = 'live', sort_order = 1, icon = 'branch', "
        "launch_url = 'https://branch.createbegreat.com', "
        "tagline = 'Plan, write and keep the canon of your stories and series.' WHERE app_id = 'branch'"
    )

    op.create_table(
        "billing_customers",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("stripe_customer_id", sa.Text, nullable=False, unique=True),
        _ts("created_at", nullable=False, default_now=True),
    )
    op.create_table(
        "subscriptions",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("plan_key", sa.Text),
        sa.Column("status", sa.Text, nullable=False),
        _ts("current_period_end"),
        sa.Column("cancel_at_period_end", sa.Boolean, nullable=False, server_default=sa.text("false")),
        _ts("last_event_created", nullable=False),
        _ts("updated_at", nullable=False),
    )
    op.create_index("ix_subscriptions_user", "subscriptions", ["user_id"])
    op.create_table(
        "billing_events",
        sa.Column("stripe_event_id", sa.Text, primary_key=True),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("status", sa.Text, nullable=False),
        _ts("created", nullable=False),
        _ts("received_at", nullable=False),
        _ts("processed_at"),
        sa.Column("error_code", sa.Text),
        sa.CheckConstraint(
            "status IN ('applied', 'ignored', 'stale', 'skipped_comped', 'unmatched', 'failed')",
            name="ck_billing_events_status",
        ),
    )
    op.create_index("ix_billing_events_user", "billing_events", ["user_id", "received_at"])
    op.create_index("ix_billing_events_status", "billing_events", ["status"])
    op.create_table(
        "device_unlinks",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_id", UUID(as_uuid=True), nullable=False),
        sa.Column("app_id", sa.Text, nullable=False),
        _ts("created_at", nullable=False),
    )
    op.create_index("ix_device_unlinks_window", "device_unlinks", ["user_id", "app_id", "created_at"])

    for stmt in (
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON billing_customers TO {APP}",
        f"GRANT SELECT, INSERT, UPDATE ON subscriptions, billing_events TO {APP}",
        f"GRANT SELECT, INSERT ON device_unlinks TO {APP}",
        f"GRANT UPDATE ON app_registry TO {APP}",
    ):
        op.execute(stmt)


def downgrade() -> None:
    op.execute(f"REVOKE UPDATE ON app_registry FROM {APP}")
    for table in ("device_unlinks", "billing_events", "subscriptions", "billing_customers"):
        op.drop_table(table)
    op.drop_constraint("ck_app_registry_availability", "app_registry", type_="check")
    for col in ("availability", "sort_order", "icon", "launch_url", "tagline"):
        op.drop_column("app_registry", col)
    op.drop_column("users", "device_seat_limit_override")
    op.drop_column("users", "story_cloud_quota_override")
