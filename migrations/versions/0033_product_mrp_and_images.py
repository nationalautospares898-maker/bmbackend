"""Add nullable product MRP and ImageKit-backed product_images table.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column("mrp", sa.Numeric(precision=14, scale=4), nullable=True),
    )
    op.create_check_constraint(
        "ck_products__mrp_nonneg",
        "products",
        "mrp IS NULL OR mrp >= 0",
    )
    op.create_index(
        "ix_products__missing_mrp",
        "products",
        ["business_id"],
        postgresql_where=sa.text("is_active AND mrp IS NULL"),
    )

    op.create_table(
        "product_images",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column("product_id", sa.UUID(), nullable=False),
        sa.Column(
            "provider",
            sa.String(length=24),
            server_default=sa.text("'imagekit'"),
            nullable=False,
        ),
        sa.Column("provider_file_id", sa.String(length=200), nullable=False),
        sa.Column("provider_file_path", sa.String(length=500), nullable=False),
        sa.Column("url", sa.String(length=1000), nullable=False),
        sa.Column("thumbnail_url", sa.String(length=1000), nullable=True),
        sa.Column("format", sa.String(length=16), nullable=True),
        sa.Column("mime_type", sa.String(length=64), nullable=False),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "display_order",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("created_by_user_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("size_bytes > 0", name="ck_product_images__size_positive"),
        sa.CheckConstraint("display_order >= 0", name="ck_product_images__order_nonneg"),
        sa.CheckConstraint(
            "mime_type IN ('image/jpeg', 'image/png', 'image/webp')",
            name="ck_product_images__mime",
        ),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "business_id",
            "provider",
            "provider_file_id",
            name="uq_product_images__provider_file",
        ),
    )
    op.create_index(
        "ix_product_images__product_order",
        "product_images",
        ["business_id", "product_id", "display_order", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_product_images__product_order", table_name="product_images")
    op.drop_table("product_images")
    op.drop_index("ix_products__missing_mrp", table_name="products")
    op.drop_constraint("ck_products__mrp_nonneg", "products", type_="check")
    op.drop_column("products", "mrp")
