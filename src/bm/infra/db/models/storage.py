"""Physical storage locations and where a product is kept (migration 0030).

`storage_locations` and `product_placements`.

The shop stores parts across several godams, each with racks, each rack with shelves.
This is the owner's own vocabulary and the tree is exactly three deep:
**godam → rack → shelf**. A product is *placed* on a shelf.

## The shape, and why each level is what it is

A **rack is a row of the godam** — the owner's words were "R1: first row as a rack, R2:
second row as a rack" — so a rack's `sequence_no` *is* its row number and its default
name is built from it. A **shelf is one cell of its rack's grid**, which is why a shelf,
alone among the three, carries `row_no` and `column_no`. Parts sit on shelves because a
shelf is the finest address the owner asked to be able to give: "the exact row, exact
slab, or exact godown section".

## What this is not

**A placement is not a quantity.** `inventory_balances` remains one row per product per
branch and the ledger remains its only writer (invariant 4); nothing here splits a stock
figure across shelves, and no table in this module has a quantity column at all. A shelf
answers *where do I find this part*, which is a different question from *how many are
there* — and keeping them separate is what lets the location tree be edited freely by a
stock keeper without any of it reaching a financial record.

That also means a product may be placed on **several** shelves. The same part genuinely
does sit in two godams, and a model that forced a single location would make the shop
lie about one of them.

## Why the hierarchy is a constraint rather than a comment

A rack whose parent is a shelf, or a godam with a parent, is a corrupt tree — and a tree
is read recursively, so one bad row misplaces everything beneath it. `CLAUDE.md §7`'s
rule applies ("if an invariant can be a constraint, make it one"), but the obvious
`CHECK` cannot see the parent's row.

The composite foreign key is what closes that. `uq_storage_locations__id_kind` makes
`(id, kind)` addressable, `parent_kind` carries the parent's kind in the child row, and
`fk_storage_locations__parent` ties the pair to a real parent of exactly that kind. With
`ck_storage_locations__hierarchy` naming the three legal shapes, the database will not
accept a rack under a shelf, a shelf directly under a godam, or a second-level godam.
`parent_kind` is therefore denormalised on purpose: it is the only way to get a
cross-row rule enforced by a constraint rather than by everybody remembering.

The same trick keeps a placement on a **shelf**: `product_placements` carries
`location_kind`, checked to be `'shelf'` and joined back through the same unique pair,
so "items are on shelves, not in godams" survives a careless insert.

## The grid

`row_no` and `column_no` are non-null for a shelf and null for a godam and a rack, and
`ck_storage_locations__grid` states both halves of that in one constraint so they cannot
drift apart and so a shelf can never carry half a coordinate.
`uq_storage_locations__shelf_cell` — partial, because only a shelf has a cell — is what
stops two shelves claiming the same cell of one rack, which would make the grid
ambiguous at precisely the point where it is meant to be an address.

## Deletion

Removing a godam that still holds racks, or a shelf that still holds parts, would
silently detach them from the tree and make the parts unfindable, so the service refuses
it with a count of what is inside and the constraints are what make that refusal true
rather than merely intended.

Every key is `RESTRICT` except the self-referencing parent key, which is `NO ACTION` —
both refuse to orphan a child, and only the latter defers its check to end-of-statement,
so one `DELETE` can still clear a whole tree at once.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from bm.infra.db.base import (
    NAME,
    NOTES,
    Base,
    created_at_column,
    updated_at_column,
)

#: The three levels, outermost first. A plain `String` column with a `CHECK` rather than
#: a Postgres enum: `infra/db/enums.py` creates every native type in migration `0001`,
#: and a fourth level is a code change the owner may ask for, not a reason to `ALTER
#: TYPE` a live database.
LOCATION_KINDS: tuple[str, ...] = ("godam", "rack", "shelf")

#: Each kind's parent, and the whole hierarchy in one place. `None` means "top level".
PARENT_KIND: dict[str, str | None] = {"godam": None, "rack": "godam", "shelf": "rack"}

#: The one kind that carries a cell in its parent's grid.
GRID_KIND = "shelf"

#: Stand-in for "no parent" inside the sibling-uniqueness indexes, for the same reason
#: `tenancy.py` needs one: SQL NULLs do not compare equal, so without a sentinel two
#: godams could share a name or a number.
NIL_UUID = uuid.UUID("00000000-0000-0000-0000-000000000000")

#: Written as a literal rather than interpolated —
#: `tests/structural/test_module_boundaries.py` forbids an f-string inside `text()`.
NIL_PARENT_SCOPE_SQL = "coalesce(parent_id, '00000000-0000-0000-0000-000000000000'::uuid)"


class StorageLocation(Base):
    """One godam, rack or shelf.

    A single self-referencing table rather than three: the levels differ only in what
    they may contain and whether they carry a cell, both of which are constraints, and
    three near-identical tables would mean three of every query, three sets of
    rename/note code, and a schema change the day the owner wants a fourth level.
    """

    __tablename__ = "storage_locations"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    #: The parent's `kind`, carried here so the hierarchy is a foreign key. Never set by
    #: a caller — the service derives it from `PARENT_KIND`.
    parent_kind: Mapped[str | None] = mapped_column(String(8), nullable=True)

    #: What the owner calls it. Defaulted to `Godam 1`, `Rack 2`, `R2S4` on creation
    #: and renameable to anything — "Main store", "Behind the counter".
    name: Mapped[str] = mapped_column(NAME, nullable=False)
    #: lower + unaccent + collapsed whitespace, so two siblings cannot differ only by
    #: case or spacing.
    normalized_name: Mapped[str] = mapped_column(NAME, nullable=False)
    #: Position among its siblings, and the number the default name is built from.
    #:
    #: **Allocated as `max + 1` and never reused.** Renaming `Godam 2` to `Main store`
    #: must not make the next godam `Godam 2` again — the number is the sibling's
    #: identity in the sequence, not a function of its current name. For a rack it is
    #: also the godam row it occupies, which is what makes `Rack 1`, `Rack 2` the owner's
    #: first and second row rather than an arbitrary ordering.
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)

    #: The shelf's cell within its rack's grid, counted from one. **Null for a godam and
    #: for a rack**, which have no cell — `ck_storage_locations__grid` enforces both
    #: directions, so neither can a shelf carry only one of the pair.
    row_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    column_no: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: The owner's reminder of which godam or shelf this is ("behind the workshop",
    #: "fast movers"). Optional everywhere.
    note: Mapped[str | None] = mapped_column(NOTES, nullable=True)

    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        # Makes `(id, kind)` addressable, which is what the composite parent key and
        # `product_placements` both point at.
        UniqueConstraint("id", "kind", name="uq_storage_locations__id_kind"),
        # `NO ACTION` (the default) rather than `RESTRICT`, and the difference is the
        # whole reason it is spelled out here. Both refuse to orphan a child; only
        # `NO ACTION` defers the check to the **end of the statement**, which is what
        # lets one `DELETE FROM storage_locations` remove a godam and its shelves
        # together — a test teardown, or an owner closing a building. `RESTRICT` fires
        # per row and would reject that even though the result is perfectly consistent.
        # Deleting a parent and leaving its children behind is still impossible.
        ForeignKeyConstraint(
            ["parent_id", "parent_kind"],
            ["storage_locations.id", "storage_locations.kind"],
            name="fk_storage_locations__parent",
        ),
        CheckConstraint(
            "kind IN ('godam', 'rack', 'shelf')",
            name="ck_storage_locations__kind",
        ),
        # The hierarchy itself. Each legal shape is named; everything else — a godam with
        # a parent, a shelf under a godam, a rack at the top — has no matching branch and
        # is refused.
        CheckConstraint(
            "(kind = 'godam' AND parent_id IS NULL AND parent_kind IS NULL)"
            " OR (kind = 'rack' AND parent_id IS NOT NULL AND parent_kind = 'godam')"
            " OR (kind = 'shelf' AND parent_id IS NOT NULL AND parent_kind = 'rack')",
            name="ck_storage_locations__hierarchy",
        ),
        CheckConstraint("sequence_no >= 1", name="ck_storage_locations__sequence_positive"),
        # A cell belongs to a shelf and to nothing else, stated in one constraint so the
        # two halves cannot drift apart and a shelf cannot carry half a coordinate.
        CheckConstraint(
            "(kind = 'shelf' AND row_no IS NOT NULL AND row_no >= 1"
            " AND column_no IS NOT NULL AND column_no >= 1)"
            " OR (kind <> 'shelf' AND row_no IS NULL AND column_no IS NULL)",
            name="ck_storage_locations__grid",
        ),
        # Sibling uniqueness, through the sentinel so top-level godams are compared to
        # each other rather than each being its own NULL scope.
        Index(
            "uq_storage_locations__sibling_name",
            "business_id",
            text(NIL_PARENT_SCOPE_SQL),
            "normalized_name",
            unique=True,
        ),
        Index(
            "uq_storage_locations__sibling_sequence",
            "business_id",
            text(NIL_PARENT_SCOPE_SQL),
            "sequence_no",
            unique=True,
        ),
        # One shelf per cell of one rack. Partial, because only a shelf has a cell.
        Index(
            "uq_storage_locations__shelf_cell",
            "parent_id",
            "row_no",
            "column_no",
            unique=True,
            postgresql_where=text("kind = 'shelf'"),
        ),
        # The tree is read parent-by-parent; this is the index that walk uses.
        Index("ix_storage_locations__parent", "business_id", "parent_id", "sequence_no"),
    )


class ProductPlacement(Base):
    """ "This part is kept on that shelf."

    Deliberately thin: two ids and nothing else. Any column here that looked like a
    quantity would immediately become a second stock figure disagreeing with the ledger,
    which is the one outcome this design exists to prevent.
    """

    __tablename__ = "product_placements"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), nullable=False
    )
    location_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    #: Always `'shelf'`. Carried so the composite key below can prove it, rather than the
    #: service being the only thing standing between a part and being "placed in a
    #: godam".
    location_kind: Mapped[str] = mapped_column(String(8), nullable=False)

    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        ForeignKeyConstraint(
            ["location_id", "location_kind"],
            ["storage_locations.id", "storage_locations.kind"],
            name="fk_product_placements__location",
            ondelete="RESTRICT",
        ),
        CheckConstraint("location_kind = 'shelf'", name="ck_product_placements__shelf_only"),
        # Placing the same part on the same shelf twice is a double-click, not a second
        # fact. The service upserts onto this.
        UniqueConstraint(
            "product_id", "location_id", name="uq_product_placements__product_location"
        ),
        # "What is on this shelf" — the shelf view's own query.
        Index("ix_product_placements__location", "business_id", "location_id"),
        # "Where is this part kept" — asked from the stock list, one product at a time.
        Index("ix_product_placements__product", "business_id", "product_id"),
    )
