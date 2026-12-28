"""Catalog and tax tables (migrations 0006–0007).

`units`, `brands`, `categories`, `tax_groups`, `tax_rates`, `tax_config_versions`,
`products`, `product_aliases`, `product_prices`.

Search design (`ARCHITECTURE.md §8`): `products.search_text` concatenates the normalised
name, SKU, brand and aliases, and is **maintained by the application** rather than by a
trigger, so the normalisation rule lives in one testable place. Fix **S-8** is the
consequence: inserting an alias must refresh the parent's `search_text`, or alias
searches silently stop working as the catalog grows.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from bm.infra.db.base import (
    NAME,
    PERCENT,
    QUANTITY,
    SHORT_TEXT,
    UNIT_PRICE,
    Base,
    created_at_column,
    updated_at_column,
)
from bm.infra.db.enums import ALIAS_TYPE, TAX_COMPONENT, TAX_MODE


class Unit(Base):
    """`allows_fraction` is what makes E-18 enforceable: a `SET` cannot be sold in
    halves, engine oil by the litre can."""

    __tablename__ = "units"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(NAME, nullable=False)
    allows_fraction: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    decimal_places: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("business_id", "code", name="uq_units__business_code"),
        CheckConstraint("decimal_places BETWEEN 0 AND 3", name="ck_units__decimal_places"),
        CheckConstraint("allows_fraction OR decimal_places = 0", name="ck_units__integer_scale"),
    )


class Brand(Base):
    __tablename__ = "brands"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(NAME, nullable=False)
    normalized_name: Mapped[str] = mapped_column(NAME, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("business_id", "normalized_name", name="uq_brands__business_name"),
    )


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(NAME, nullable=False)
    normalized_name: Mapped[str] = mapped_column(NAME, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("business_id", "normalized_name", name="uq_categories__business_name"),
    )


class TaxConfigVersion(Base):
    """Created but unused while `tax.mode = estimate_only` (`DATA-MODEL.md §3.15`).

    It exists now so enabling GST later is configuration and data entry, not a schema
    migration on a live financial database.
    """

    __tablename__ = "tax_config_versions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    mode: Mapped[str] = mapped_column(
        TAX_MODE, nullable=False, server_default=text("'estimate_only'::tax_mode")
    )
    prices_include_tax: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    effective_from: Mapped[datetime] = created_at_column()
    effective_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    notes: Mapped[str | None] = mapped_column(SHORT_TEXT, nullable=True)


class TaxGroup(Base):
    __tablename__ = "tax_groups"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(NAME, nullable=False)
    #: Never invented. Null until the owner's accountant supplies it.
    hsn_code: Mapped[str | None] = mapped_column(String(16), nullable=True)

    __table_args__ = (UniqueConstraint("business_id", "code", name="uq_tax_groups__business_code"),)


class TaxRate(Base):
    """**No rates are seeded.** The system has no opinion about the shop's tax status
    (FR-TAX-004)."""

    __tablename__ = "tax_rates"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tax_group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tax_groups.id", ondelete="RESTRICT"), nullable=False
    )
    component: Mapped[str] = mapped_column(TAX_COMPONENT, nullable=False)
    rate_percent: Mapped[Decimal] = mapped_column(PERCENT, nullable=False)
    effective_from: Mapped[datetime] = created_at_column()
    effective_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tax_group_id", "component", "effective_from", name="uq_tax_rates__scope"),
        CheckConstraint("rate_percent >= 0", name="ck_tax_rates__nonneg"),
    )


class Product(Base):
    __tablename__ = "products"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    #: As printed on the bill.
    name: Mapped[str] = mapped_column(NAME, nullable=False)
    #: lower + unaccent + collapsed whitespace.
    normalized_name: Mapped[str] = mapped_column(NAME, nullable=False)
    #: Part code as entered.
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: lower, separators (`-`, `/`, `.`, space) stripped — so `JK-123`, `jk 123`,
    #: `jk123` and `JK.123` all match the same product (FR-CAT-006).
    normalized_sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    barcode: Mapped[str | None] = mapped_column(String(64), nullable=True)

    brand_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("brands.id", ondelete="RESTRICT"), nullable=True
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), nullable=True
    )
    unit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("units.id", ondelete="RESTRICT"), nullable=False
    )
    tax_group_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tax_groups.id", ondelete="RESTRICT"), nullable=True
    )
    hsn_code: Mapped[str | None] = mapped_column(String(16), nullable=True)

    default_selling_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, nullable=False)
    #: Maximum Retail Price (owner feature, 2026-12-28). Separate from the selling
    #: price and strictly nullable — never fabricated from `default_selling_price`.
    mrp: Mapped[Decimal | None] = mapped_column(UNIT_PRICE, nullable=True)
    #: Visible only with `catalog.cost.read`, and **omitted** from the response rather
    #: than nulled, so a careless client render cannot leak it (FR-CAT-004).
    last_cost_price: Mapped[Decimal | None] = mapped_column(UNIT_PRICE, nullable=True)
    reorder_level: Mapped[Decimal | None] = mapped_column(QUANTITY, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    #: When it was deleted from the Stock screen; `NULL` again once restored. The row
    #: itself is never removed (FR-CAT-009).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: name + sku + brand + aliases, normalised; maintained by the application.
    search_text: Mapped[str] = mapped_column(Text, nullable=False)
    #: Periodically refreshed; a stable tie-break for search ranking.
    sales_rank: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        CheckConstraint("default_selling_price >= 0", name="ck_products__price_nonneg"),
        CheckConstraint("mrp IS NULL OR mrp >= 0", name="ck_products__mrp_nonneg"),
        CheckConstraint(
            "deleted_at IS NULL OR NOT is_active", name="ck_products__deleted_is_inactive"
        ),
        Index(
            "ix_products__missing_mrp",
            "business_id",
            postgresql_where=text("is_active AND mrp IS NULL"),
        ),
        Index(
            "uq_products__business_sku",
            "business_id",
            "normalized_sku",
            unique=True,
            postgresql_where=text("normalized_sku IS NOT NULL"),
        ),
        Index(
            "uq_products__business_barcode",
            "business_id",
            "barcode",
            unique=True,
            postgresql_where=text("barcode IS NOT NULL"),
        ),
    )


class ProductImage(Base):
    """Product image metadata stored in PostgreSQL; binary files live in ImageKit.

    Multiple images are supported per canonical `products.id` and shared across Stock
    and Inventory. Private provider keys never leave the backend.
    """

    __tablename__ = "product_images"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'imagekit'")
    )
    provider_file_id: Mapped[str] = mapped_column(String(200), nullable=False)
    provider_file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    thumbnail_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    format: Mapped[str | None] = mapped_column(String(16), nullable=True)
    mime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="ck_product_images__size_positive"),
        CheckConstraint("display_order >= 0", name="ck_product_images__order_nonneg"),
        CheckConstraint(
            "mime_type IN ('image/jpeg', 'image/png', 'image/webp')",
            name="ck_product_images__mime",
        ),
        UniqueConstraint(
            "business_id",
            "provider",
            "provider_file_id",
            name="uq_product_images__provider_file",
        ),
        Index(
            "ix_product_images__product_order",
            "business_id",
            "product_id",
            "display_order",
            "created_at",
        ),
    )


class ProductAlias(Base):
    """Alias rows are joined, not duplicated into the product row, so editing an alias
    does not rewrite products (`ARCHITECTURE.md §8`)."""

    __tablename__ = "product_aliases"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    alias: Mapped[str] = mapped_column(String(128), nullable=False)
    normalized_alias: Mapped[str] = mapped_column(String(128), nullable=False)
    alias_type: Mapped[str] = mapped_column(ALIAS_TYPE, nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint(
            "business_id",
            "normalized_alias",
            "alias_type",
            name="uq_product_aliases__business_alias",
        ),
    )


class ProductPrice(Base):
    """Price history (P2). **Invoices never read this table** — they carry their own
    immutable snapshot, so a later price change cannot rewrite a past bill."""

    __tablename__ = "product_prices"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    selling_price: Mapped[Decimal] = mapped_column(UNIT_PRICE, nullable=False)
    effective_from: Mapped[datetime] = created_at_column()
    effective_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    changed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(SHORT_TEXT, nullable=True)


# --- search indexes -----------------------------------------------------------
#
# These five are what make product search reach an index instead of scanning the
# catalogue (migration `0018`). They are declared here, in ORM metadata, for a reason
# that is about safety rather than tidiness.
#
# Migration `0018` writes them as raw `CREATE INDEX ... USING ...` DDL, because an
# operator class on a *partial* index is more legible as DDL than as Alembic keyword
# arguments. That is still true. But an object the migrations create and the metadata
# does not know about is an object `alembic revision --autogenerate` proposes to
# **drop** — and the 30 October 2026 audit found exactly that: `alembic check` reported
# twelve removals, eleven of them indexes, five of them these. Nothing was broken yet;
# the next autogenerated migration would have broken it, silently, by deleting the
# indexes that NFR-PERF-001 depends on.
#
# So the definitions are mirrored here. `postgresql_ops` carries the operator class and
# `postgresql_where` the partial predicate, so what autogenerate compares against is the
# index that actually exists. `tests/invariants/test_schema_drift.py` asserts the two
# agree and fails on any difference, which is what keeps this file honest as the schema
# changes.
#
# `business_id` leads each prefix index so a scan is confined to one tenant before the
# pattern is considered.

#: Partial, matching `uq_products__business_sku`'s own predicate: a product without a
#: part code has nothing to prefix-match.
Index(
    "ix_products__sku_prefix",
    Product.business_id,
    Product.normalized_sku,
    postgresql_ops={"normalized_sku": "text_pattern_ops"},
    postgresql_where=text("normalized_sku IS NOT NULL"),
)
#: `text_pattern_ops` is required, not an optimisation: under a non-C collation a plain
#: btree index cannot serve `LIKE 'abc%'` at all and the planner ignores it.
Index(
    "ix_products__name_prefix",
    Product.business_id,
    Product.normalized_name,
    postgresql_ops={"normalized_name": "text_pattern_ops"},
)
#: The contains/fuzzy tier filters on `search_text`, so that is the column indexed —
#: not the one that reads more naturally.
Index(
    "ix_products__search_trgm",
    Product.search_text,
    postgresql_using="gin",
    postgresql_ops={"search_text": "gin_trgm_ops"},
)
#: The import matcher filters `normalized_name` with `%` (FR-IMP-006).
Index(
    "ix_products__name_trgm",
    Product.normalized_name,
    postgresql_using="gin",
    postgresql_ops={"normalized_name": "gin_trgm_ops"},
)
Index(
    "ix_product_aliases__prefix",
    ProductAlias.business_id,
    ProductAlias.normalized_alias,
    postgresql_ops={"normalized_alias": "text_pattern_ops"},
)
