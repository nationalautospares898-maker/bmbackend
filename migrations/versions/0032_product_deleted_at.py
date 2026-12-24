"""When a product was deleted, so it can be brought back for ten days.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-24

The owner asked for a delete button on the stock list, and "a separate section for deleted
stock for recovery up to 10 days".

Deleting stays what FR-CAT-009 says it is: `is_active = false`, never a `DELETE`, because
old bills and the stock ledger refer to the row. What was missing is *when*, which is the
only thing needed to say how long is left. The length of the window is a setting
(`catalog.deleted_recovery_days`), so it is not written here.

No backfill: a product withdrawn before this migration has no known deletion time, and
inventing one would put it in front of the owner as something they had just deleted.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("products", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_products__deleted_is_inactive", "products", "deleted_at IS NULL OR NOT is_active"
    )


def downgrade() -> None:
    # Deleted products stay withdrawn; only the time, and so the way back, is lost.
    op.drop_constraint("ck_products__deleted_is_inactive", "products", type_="check")
    op.drop_column("products", "deleted_at")
