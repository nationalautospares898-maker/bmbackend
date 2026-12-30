"""Add nullable purge marker columns to invoices for owner-controlled removal from app views.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-30

Physical `DELETE` on `invoices` remains revoked from `bm_app`, and every foreign key
referencing `invoices.id` stays `ON DELETE RESTRICT`. Marking a cancelled bill as purged
hides it from every application bill list and detail view while keeping the immutable
invoice number, stock movements, payments, credit notes, revisions and audit log intact.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

APP_ROLE = "bm_app"

_PREVIOUS_INVOICE_EDITABLE_COLUMNS = (
    "status",
    "cancelled_at",
    "cancelled_by_user_id",
    "cancellation_reason",
    "amount_paid",
    "payment_status",
    "updated_at",
    "customer_id",
    "customer_name_snapshot",
    "customer_business_name_snapshot",
    "vehicle_number_snapshot",
    "mechanic_name_snapshot",
    "phone_snapshot",
    "notes",
    "due_date",
    "subtotal",
    "discount_total",
    "tax_total",
    "rounding_adjustment",
    "total",
    "cost_total",
    "oversell_override",
    "oversell_reason",
    "version",
)

_PURGE_COLUMNS = (
    "purged_at",
    "purged_by_user_id",
)


def _app_role_exists() -> bool:
    bind = op.get_bind()
    return bool(
        bind.execute(
            sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": APP_ROLE}
        ).first()
    )


def upgrade() -> None:
    op.add_column(
        "invoices",
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "invoices",
        sa.Column("purged_by_user_id", sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        "fk_invoices__purged_by_user_id",
        "invoices",
        "users",
        ["purged_by_user_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_invoices__purged_only_cancelled",
        "invoices",
        "purged_at IS NULL OR status = 'cancelled'",
    )
    op.create_index(
        "ix_invoices__purged_at",
        "invoices",
        ["business_id", "purged_at"],
        postgresql_where=sa.text("purged_at IS NOT NULL"),
    )

    if _app_role_exists():
        # Column-level GRANT replaces prior grants, so list every writable column explicitly.
        # DELETE and TRUNCATE stay revoked.
        allowed = ", ".join((*_PREVIOUS_INVOICE_EDITABLE_COLUMNS, *_PURGE_COLUMNS))
        op.execute(f"REVOKE UPDATE ON invoices FROM {APP_ROLE}")
        op.execute(f"GRANT UPDATE ({allowed}) ON invoices TO {APP_ROLE}")


def downgrade() -> None:
    if _app_role_exists():
        allowed = ", ".join(_PREVIOUS_INVOICE_EDITABLE_COLUMNS)
        op.execute(f"REVOKE UPDATE ON invoices FROM {APP_ROLE}")
        op.execute(f"GRANT UPDATE ({allowed}) ON invoices TO {APP_ROLE}")

    op.drop_index("ix_invoices__purged_at", table_name="invoices")
    op.drop_constraint("ck_invoices__purged_only_cancelled", "invoices", type_="check")
    op.drop_constraint("fk_invoices__purged_by_user_id", "invoices", type_="foreignkey")
    op.drop_column("invoices", "purged_by_user_id")
    op.drop_column("invoices", "purged_at")
