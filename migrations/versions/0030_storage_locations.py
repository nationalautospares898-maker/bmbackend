"""Storage locations (godam → rack → shelf) and which shelf a product is kept on.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-17

The owner asked for the Stock area to be arranged the way the shop physically is:
godams, numbered from one and renameable to whatever that building is actually called,
each holding racks, each rack holding shelves, with the parts kept on a shelf visible
and filterable. Levels can be added or removed, and any level can carry a note —
"behind the workshop", "fast movers" — because a number alone does not tell the owner
which building they meant.

## The shape, in the owner's own words (2026-12-18)

> godam 1 as a folder ... when I click into a particular godam, it should open racks,
> like R1: first row as a rack, R2: second row as a rack ... inside the rack we then
> have multiple shelves. Shelves are arranged in columns and rows of that particular
> rack.

So a **rack is a row of the godam** — which is why a rack's default name is `R1`, `R2`,
`R3` and why `sequence_no` is that row number — and a **shelf is one cell of that rack's
grid**, carrying its own `row_no` and `column_no`. Parts are kept on a **shelf**: the
finest address the owner asked to be able to give.

## What this migration deliberately does not do

**It adds no quantity column anywhere, and it does not touch `inventory_balances` or
`stock_movements`.** The owner's choice (2026-12-17, unchanged by the reshape) was that
a location records *where a part is kept*, not *how many are there*: the stock figure
stays one number per product, owned by the ledger, and invariant 4 is untouched. A
quantity on a shelf would immediately be a second stock figure capable of disagreeing
with the ledger, with nothing to reconcile the two — and selling from a shelf would have
to become a question the cashier answers at the counter.

The consequence worth stating: a product may be placed on **several** shelves, because a
part genuinely does sit in two godams and no figure has to be split between them.

## Why the hierarchy is in the schema rather than in the service

A rack under a shelf, or a godam with a parent, corrupts the tree for everything beneath
it, and a `CHECK` cannot see the parent's row. So `(id, kind)` is made unique, each child
carries its `parent_kind`, and a composite foreign key ties the pair to a real parent of
exactly that kind; `ck_storage_locations__hierarchy` then names the only three legal
shapes. The same pair keeps a placement on a `shelf` rather than on a godam or a rack.
`infra/db/models/storage.py` carries the full reasoning.

## The grid

`row_no` and `column_no` are **non-null for a shelf and null for everything else** — a
godam has no cell and neither does a rack, and `ck_storage_locations__grid` refuses a row
that says otherwise rather than leaving the service as the only thing enforcing it.
`uq_storage_locations__shelf_cell` is what stops two shelves occupying the same cell of
the same rack, which would make the grid ambiguous exactly where it is meant to be an
address.

## Deletion

Removing a godam that still holds racks, or a shelf that still holds parts, would leave
them orphaned and the parts unfindable; the service refuses with a count of what is
inside, and these constraints are what make that refusal true rather than merely
intended. The self-referencing parent key is `NO ACTION` rather than `RESTRICT` so that
the check lands at end-of-statement and a whole tree can still be dropped in one
`DELETE`; every other key is `RESTRICT`.

## Privileges

No `GRANT` is issued here, and none is missing. Both tables are ordinary mutable
reference data — not append-only financial records — so they are covered by the
`ALTER DEFAULT PRIVILEGES` the role bootstrap runs before any migration, exactly as
`storage_locations`' neighbours in `0006`, `0008`, `0012` and `0025` are.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Mirrors `infra/db/models/storage.py`'s constant of the same name. Written literally
#: in both places rather than imported, because a migration must keep describing the
#: schema it created even after the model moves on.
_NIL_PARENT_SCOPE = "coalesce(parent_id, '00000000-0000-0000-0000-000000000000'::uuid)"


def upgrade() -> None:
    op.create_table(
        "storage_locations",
        sa.Column("id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("parent_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column("parent_kind", sa.String(length=8), nullable=True),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("normalized_name", sa.String(length=200), nullable=False),
        sa.Column("sequence_no", sa.Integer(), nullable=False),
        # The shelf's cell in its rack's grid. Null for a godam and for a rack, which
        # have no cell — `ck_storage_locations__grid` is what makes that true.
        sa.Column("row_no", sa.Integer(), nullable=True),
        sa.Column("column_no", sa.Integer(), nullable=True),
        sa.Column("note", sa.String(length=2000), nullable=True),
        sa.Column("created_by_user_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        # `(id, kind)` is what the self-referencing parent key and `product_placements`
        # both point at, so it has to be unique in its own right.
        sa.UniqueConstraint("id", "kind", name="uq_storage_locations__id_kind"),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="RESTRICT"),
        # `NO ACTION`, not `RESTRICT` — see `models/storage.py`. Both refuse to orphan
        # a child; only this one defers the check to end-of-statement, so a single
        # `DELETE` may remove a godam together with everything under it.
        sa.ForeignKeyConstraint(
            ["parent_id", "parent_kind"],
            ["storage_locations.id", "storage_locations.kind"],
            name="fk_storage_locations__parent",
        ),
        sa.CheckConstraint(
            "kind IN ('godam', 'rack', 'shelf')",
            name="ck_storage_locations__kind",
        ),
        sa.CheckConstraint(
            "(kind = 'godam' AND parent_id IS NULL AND parent_kind IS NULL)"
            " OR (kind = 'rack' AND parent_id IS NOT NULL AND parent_kind = 'godam')"
            " OR (kind = 'shelf' AND parent_id IS NOT NULL AND parent_kind = 'rack')",
            name="ck_storage_locations__hierarchy",
        ),
        sa.CheckConstraint("sequence_no >= 1", name="ck_storage_locations__sequence_positive"),
        # A cell belongs to a shelf and to nothing else. Stated as one constraint over
        # both columns so "a shelf has both" and "nothing else has either" cannot drift
        # apart, and so a shelf can never carry half a coordinate.
        sa.CheckConstraint(
            "(kind = 'shelf' AND row_no IS NOT NULL AND row_no >= 1"
            " AND column_no IS NOT NULL AND column_no >= 1)"
            " OR (kind <> 'shelf' AND row_no IS NULL AND column_no IS NULL)",
            name="ck_storage_locations__grid",
        ),
    )

    # Sibling uniqueness, through the NULL sentinel: without it two top-level godams
    # would each be their own scope (NULLs do not compare equal) and could share a name
    # or a number. Same mechanism, and same reason, as `settings`' scope index in `0002`.
    op.create_index(
        "uq_storage_locations__sibling_name",
        "storage_locations",
        ["business_id", sa.literal_column(_NIL_PARENT_SCOPE), "normalized_name"],
        unique=True,
    )
    op.create_index(
        "uq_storage_locations__sibling_sequence",
        "storage_locations",
        ["business_id", sa.literal_column(_NIL_PARENT_SCOPE), "sequence_no"],
        unique=True,
    )
    # One shelf per cell. Partial, because only a shelf has a cell and a partial unique
    # index is the only kind that can say so — the nulls on every godam and rack row
    # would otherwise make this index meaningless rather than merely unused.
    op.create_index(
        "uq_storage_locations__shelf_cell",
        "storage_locations",
        ["parent_id", "row_no", "column_no"],
        unique=True,
        postgresql_where=sa.text("kind = 'shelf'"),
    )
    # The tree is walked one parent at a time, in sibling order.
    op.create_index(
        "ix_storage_locations__parent",
        "storage_locations",
        ["business_id", "parent_id", "sequence_no"],
        unique=False,
    )

    op.create_table(
        "product_placements",
        sa.Column("id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("business_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("location_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("location_kind", sa.String(length=8), nullable=False),
        sa.Column("created_by_user_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["business_id"], ["businesses.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["location_id", "location_kind"],
            ["storage_locations.id", "storage_locations.kind"],
            name="fk_product_placements__location",
            ondelete="RESTRICT",
        ),
        # Parts live on shelves. The composite key above proves the row points at a real
        # location; this proves it is the right level of one.
        sa.CheckConstraint("location_kind = 'shelf'", name="ck_product_placements__shelf_only"),
        # Placing the same part on the same shelf twice is a double-click, not a second
        # fact — the service upserts onto this.
        sa.UniqueConstraint(
            "product_id", "location_id", name="uq_product_placements__product_location"
        ),
    )
    op.create_index(
        "ix_product_placements__location",
        "product_placements",
        ["business_id", "location_id"],
        unique=False,
    )
    op.create_index(
        "ix_product_placements__product",
        "product_placements",
        ["business_id", "product_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drops both tables.

    Safe in a way most downgrades in this project are not: neither table holds a
    financial record, nothing outside this module references either of them, and no
    existing column was altered on the way up. What is lost is the arrangement of the
    shop — which shelf a part is kept on — and not a rupee or a unit of stock.

    `product_placements` goes first: its composite foreign key points into
    `storage_locations`, and `RESTRICT` means the parent cannot be dropped while a
    placement still references it.
    """
    op.drop_index("ix_product_placements__product", table_name="product_placements")
    op.drop_index("ix_product_placements__location", table_name="product_placements")
    op.drop_table("product_placements")

    op.drop_index("ix_storage_locations__parent", table_name="storage_locations")
    op.drop_index("uq_storage_locations__shelf_cell", table_name="storage_locations")
    op.drop_index("uq_storage_locations__sibling_sequence", table_name="storage_locations")
    op.drop_index("uq_storage_locations__sibling_name", table_name="storage_locations")
    op.drop_table("storage_locations")
