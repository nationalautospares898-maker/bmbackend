"""The godam → rack → shelf tree, and which shelf a part is kept on.

Owner request, 2026-12-17; reshaped to its present three levels 2026-12-18. The Stock
area is arranged the way the shop physically is: godams numbered from one, each holding
racks, each rack holding a grid of shelves, with the parts on a shelf listed and
filterable. Any level can be added or removed, and any level can carry a note, because
"Godam 2" does not tell the owner which building that was.

## The shape, in the owner's own words

> godam 1 as a folder ... when I click into a particular godam, it should open racks,
> like R1: first row as a rack, R2: second row as a rack ... inside the rack we then
> have multiple shelves. Shelves are arranged in columns and rows of that particular
> rack.

A **rack is a row of its godam**, so a rack's `sequence_no` *is* its row number and its
default name is `Rack 1`, `Rack 2`, `Rack 3` from it. A **shelf is one cell of its rack's
grid** and is the only kind carrying `row_no` and `column_no`; its default name is
`R1S1`, `R1S2`, `R1S3` — the rack's number, then its own. Parts are kept on **shelves** —
the finest address the owner asked to be able to give.

## The one thing to keep straight

**A placement is a place, not a quantity.** The owner chose this explicitly over
per-shelf stock: `inventory_balances` stays one row per product, the ledger stays its
only writer (invariant 4), and nothing in this module writes to it or to
`stock_movements`. The figure a shelf shows beside a part is that part's **whole stock
figure**, read through `InventoryService` — not a share of it — and the API names it
`stock_quantity` with that meaning fixed in `API-SPECIFICATION.md`.

That is also why a part may be placed on several shelves at once. A part really does sit
in two godams, and with no figure to divide there is nothing to go wrong when it does.

## Permissions, and why no new one was invented

Reads require `catalog.read`; every write requires `catalog.write`. Neither is a new
name: `CLAUDE.md §8` forbids inventing permission strings without changing `PRD.md §3.2`
and the role mapping, and `catalog.write` already resolves to exactly the people who
should be allowed to rearrange a godam — owner, manager and stock keeper — while
keeping the cashier, accountant and auditor out. `inventory.adjust` would have been the
wrong name for the same set: nothing here adjusts a quantity. (`mechanics/service.py`
reuses `customer.manage` on the same reasoning.)

## Numbering

A new sibling takes `max(sequence_no) + 1` within its parent and is named `Godam 3` /
`Rack 2` / `R2S4` from that number. The number is **never reused and never
derived from the name**: renaming `Godam 2` to `Main store` must not make the next godam
a second `Godam 2`, and deleting the last rack must not make the next one collide with a
rack that was renamed. Siblings are unique on both name and number in the database, so
two racks cannot quietly become the same place — and `create` retries on that index
rather than failing, because two people pressing `+` at the same moment both compute the
same next number and the second one's correct answer is simply the number after it.

## Where a new shelf lands

A rack is **one column of shelves** (owner request, 2026-12-23), so `create` puts a new
one below the rack's last, in column 1, and at `1-1` when the rack is empty. The
application never names a cell. The API still accepts one, and shelves added before that
date may sit side by side; both are listed in `sequence_no` order. An occupied cell is
refused with a sentence rather than retried: unlike a sequence number, the caller asked
for *that* square and silently moving it would misfile the part.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from bm.domain.audit import service as audit
from bm.domain.audit.service import AuditAction
from bm.domain.auth.permissions import Permission
from bm.domain.inventory.service import InventoryService
from bm.domain.notifications import service as notifications
from bm.domain.shared.context import AuthContext
from bm.domain.shared.errors import LocationNotEmpty, NotFound, ValidationFailed
from bm.domain.shared.normalize import normalize_name
from bm.infra.db.enums import NotificationKind

#: The three levels, outermost first. Mirrors `infra/db/models/storage.py`.
KINDS: tuple[str, ...] = ("godam", "rack", "shelf")

#: Each kind's parent. `None` means the kind sits at the top of the tree.
PARENT_KIND: dict[str, str | None] = {"godam": None, "rack": "godam", "shelf": "rack"}

#: What a default name is built from. The owner's own word for the building is `godam`;
#: `warehouse` appears nowhere a user can see. A shelf's default name is built from its
#: rack's number instead (`R1S4`), so its label here is only used in sentences.
KIND_LABEL: dict[str, str] = {"godam": "Godam", "rack": "Rack", "shelf": "Shelf"}

#: The one kind that occupies a cell of its parent's grid.
GRID_KIND = "shelf"

#: Ordering for a flat tree read: parents before children, siblings in sequence.
#: Written out rather than ordered by `kind`, which would sort `rack` before `godam`.
_DEPTH_SQL = "CASE l.kind WHEN 'godam' THEN 1 WHEN 'rack' THEN 2 ELSE 3 END"

#: `CLAUDE.md §6` — no unbounded query. A shop that passes either of these has a
#: different problem from a missing page of results, so the cap is a cap, not a cursor.
#:
#: The tree cap is deliberately generous because shelves multiply the node count: five
#: godams of six racks of twenty shelves is 635 rows, and the whole tree is fetched once
#: so that drilling godam → rack → shelf is instant rather than a request per level.
MAX_TREE_SIZE = 2000
MAX_SHELF_ITEMS = 200

#: Longest a name or note may be, matching `NAME` and `NOTES` in `infra/db/base.py`.
MAX_NAME_LENGTH = 200
MAX_NOTE_LENGTH = 2000

#: Largest cell coordinate a caller may name. A rack with more than this many rows or
#: columns is a typo, not a rack, and the bound keeps a mistyped `9999` from drawing a
#: grid the screen cannot render.
MAX_GRID_COORDINATE = 100

#: How many times `create` re-reads `max(sequence_no)` after losing a race for it.
#:
#: Two people pressing `+` on the same rack in the same instant both compute the same
#: next number, and `uq_storage_locations__sibling_sequence` lets exactly one of them
#: keep it. The loser's correct outcome is **the next number**, not an error for doing
#: something completely ordinary. Three is well past what a shop with two counters can
#: produce, and bounded so a genuine constraint fault cannot spin.
SEQUENCE_RETRIES = 3


@dataclass(frozen=True, slots=True)
class LocationView:
    """One godam, rack or shelf, with enough context to draw its row or square."""

    id: uuid.UUID
    kind: str
    parent_id: uuid.UUID | None
    name: str
    sequence_no: int
    #: The shelf's cell in its rack's grid. `None` for a godam and for a rack, which
    #: occupy no cell.
    row_no: int | None
    column_no: int | None
    note: str | None
    #: Direct children — racks in this godam, shelves on this rack. Zero for a shelf.
    child_count: int
    #: Parts placed at or below here. For a godam it counts every part on every shelf
    #: beneath it, so the owner can see which building is carrying the catalogue.
    item_count: int


@dataclass(frozen=True, slots=True)
class PlacedProduct:
    """A part kept on a shelf.

    `stock_quantity` is the product's **entire** stock figure, from the ledger — not a
    per-shelf count, which this design does not have. `MovementReport` and the Stock
    list read the same number, so the two screens cannot disagree.
    """

    product_id: uuid.UUID
    name: str
    sku: str | None
    stock_quantity: Decimal
    reorder_level: Decimal | None
    #: Every shelf this part is on, this one included — so a shelf view can say "also in
    #: Godam 2" rather than implying the part is only here.
    placement_count: int
    #: Product MRP (`None` when not entered yet). Read from canonical `products.mrp`.
    mrp: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PlacementPath:
    """Where one part is kept, spelled out: `Godam 1 > Rack 2 > R2S3`."""

    shelf_id: uuid.UUID
    shelf_name: str
    #: The shelf's cell, so the Stock list can print the address without re-reading the
    #: tree to find out where the shelf sits.
    row_no: int
    column_no: int
    rack_id: uuid.UUID
    rack_name: str
    godam_id: uuid.UUID
    godam_name: str
    code: str = ""


@dataclass(frozen=True, slots=True)
class ProductLocationCode:
    """Compact billing display location derived from saved `storage_locations` sequence numbers."""

    shelf_id: uuid.UUID
    shelf_name: str
    rack_id: uuid.UUID
    rack_name: str
    godam_id: uuid.UUID
    godam_name: str
    godam_sequence_no: int
    rack_sequence_no: int
    shelf_sequence_no: int
    code: str


def _clean(value: str) -> str:
    """Collapse whitespace. `  Main   store ` and `Main store` are one name."""
    return " ".join(value.split())


def format_location_code(
    *,
    godam_sequence_no: int,
    rack_name: str,
    rack_sequence_no: int,
    shelf_sequence_no: int,
) -> str:
    """Single authoritative compact location-code formatter.

    - Un-renamed default rack (`Rack 1`, `Rack 2`, … matching its own `sequence_no`):
      `G{godam}R{rack}S{shelf}` (e.g. `G1R1S3`).
    - Renamed rack (e.g. `A`, `B`, `C`):
      `G{godam}{rack_name}{shelf}` (e.g. `G1A3`, `G1B4`, `G1C3`).
    """
    clean_rack = _clean(rack_name)
    default_match = re.fullmatch(r"rack\s+(\d+)", clean_rack, flags=re.IGNORECASE)
    if default_match and int(default_match.group(1)) == rack_sequence_no:
        return f"G{godam_sequence_no}R{rack_sequence_no}S{shelf_sequence_no}"
    rack_label = clean_rack or f"R{rack_sequence_no}"
    return f"G{godam_sequence_no}{rack_label}{shelf_sequence_no}"


def _default_name(kind: str, *, sequence_no: int, rack_no: int) -> str:
    """What the server calls a place the owner just added.

    A godam is `Godam 3` and a rack is `Rack 2`. A shelf is `R2S4` — rack 2, shelf 4 —
    so its name alone says which rack to walk to (owner request, 2026-12-23).

    Both halves are sequence numbers, never names or cells. The rack half therefore
    survives the rack being renamed, and the shelf half simply counts up whichever square
    the shelf is put in: after `R1S3` comes `R1S4`.
    """
    if kind == GRID_KIND:
        return f"R{rack_no}S{sequence_no}"
    return f"{KIND_LABEL[kind]} {sequence_no}"


class LocationService:
    def __init__(self, session: Session) -> None:
        self._session = session

    # --- reads ----------------------------------------------------------------

    def tree(self, ctx: AuthContext) -> list[LocationView]:
        """Every location in the business, ordered parents-first.

        Returned flat rather than nested. The tree is at most three deep and the client
        assembles it from `parent_id` in one pass, which keeps this a single query and
        keeps the response shape the same whether a godam has one rack or nine.

        Fetching the whole tree at once is what makes the drill-down instant: opening a
        godam, then a rack, then a shelf is local navigation over data already in hand,
        not three round trips while a shopkeeper waits at the counter.

        The counts come from the same statement for a reason: fetching them per row
        would be a query per shelf on a screen whose whole purpose is to show every
        shelf at once.
        """
        ctx.require(Permission.CATALOG_READ)
        rows = self._session.execute(
            text(
                " WITH loc AS ("
                "   SELECT id, kind, parent_id, name, sequence_no, row_no, column_no, note"
                "     FROM storage_locations WHERE business_id = :business_id"
                " ),"
                # Fixed depth is what lets this be three joins instead of a recursive
                # CTE: every shelf knows its rack and its godam by construction.
                " shelf AS ("
                "   SELECT s.id AS shelf_id, r.id AS rack_id, g.id AS godam_id"
                "     FROM loc s"
                "     JOIN loc r ON r.id = s.parent_id"
                "     JOIN loc g ON g.id = r.parent_id"
                "    WHERE s.kind = 'shelf'"
                " ),"
                " held AS ("
                # `pr.id`, not `p.id`: a deleted part keeps its shelf but is not on show.
                "   SELECT sh.shelf_id, sh.rack_id, sh.godam_id, count(pr.id) AS items"
                "     FROM shelf sh"
                "     LEFT JOIN product_placements p ON p.location_id = sh.shelf_id"
                "     LEFT JOIN products pr ON pr.id = p.product_id AND pr.is_active"
                "    GROUP BY sh.shelf_id, sh.rack_id, sh.godam_id"
                " )"
                " SELECT l.id, l.kind, l.parent_id, l.name, l.sequence_no,"
                "        l.row_no, l.column_no, l.note,"
                "        (SELECT count(*) FROM loc c WHERE c.parent_id = l.id)"
                "          AS child_count,"
                "        coalesce(("
                "          SELECT sum(h.items) FROM held h"
                "           WHERE (l.kind = 'shelf' AND h.shelf_id = l.id)"
                "              OR (l.kind = 'rack'  AND h.rack_id  = l.id)"
                "              OR (l.kind = 'godam' AND h.godam_id = l.id)"
                "        ), 0) AS item_count"
                "   FROM loc l"
                f"  ORDER BY {_DEPTH_SQL}, l.sequence_no"
                "  LIMIT :limit"
            ),
            {"business_id": ctx.business_id, "limit": MAX_TREE_SIZE},
        ).all()
        return [
            LocationView(
                id=row.id,
                kind=row.kind,
                parent_id=row.parent_id,
                name=row.name,
                sequence_no=row.sequence_no,
                row_no=row.row_no,
                column_no=row.column_no,
                note=row.note,
                child_count=int(row.child_count),
                item_count=int(row.item_count),
            )
            for row in rows
        ]

    def shelf_contents(
        self, ctx: AuthContext, shelf_id: uuid.UUID, *, limit: int = MAX_SHELF_ITEMS
    ) -> list[PlacedProduct]:
        """The parts kept on one shelf, with each part's stock figure.

        The quantities are fetched through `InventoryService.balances`, not read from
        `inventory_balances` here: that table belongs to the inventory module
        (`CLAUDE.md §4`), and going through its service is also what keeps the figure on
        this screen identical to the one on the Stock list.

        A part that has never been stocked has no balance row at all, and is shown with
        a quantity of zero rather than omitted. It is genuinely on the shelf — somebody
        put it there — and hiding it would make the shelf view disagree with the shelf.
        """
        ctx.require(Permission.CATALOG_READ)
        shelf = self._require_location(ctx, shelf_id)
        if shelf.kind != GRID_KIND:
            # Not a 404: the location exists and the caller may see it. They have asked
            # a question only a shelf can answer.
            raise ValidationFailed({"location_id": "Only a shelf holds items."})

        rows = self._session.execute(
            text(
                " SELECT pl.product_id, pr.name, pr.sku, pr.reorder_level, pr.mrp,"
                "        (SELECT count(*) FROM product_placements o"
                "          WHERE o.product_id = pl.product_id) AS placement_count"
                "   FROM product_placements pl"
                "   JOIN products pr ON pr.id = pl.product_id"
                "  WHERE pl.business_id = :business_id AND pl.location_id = :shelf_id"
                "    AND pr.is_active"
                "  ORDER BY pr.name ASC"
                "  LIMIT :limit"
            ),
            {
                "business_id": ctx.business_id,
                "shelf_id": shelf_id,
                "limit": min(limit, MAX_SHELF_ITEMS),
            },
        ).all()
        if not rows:
            return []

        balances = {
            row.product_id: row.quantity
            for row in InventoryService(self._session).balances(
                ctx, product_ids=[row.product_id for row in rows], limit=MAX_SHELF_ITEMS
            )
        }
        return [
            PlacedProduct(
                product_id=row.product_id,
                name=row.name,
                sku=row.sku,
                stock_quantity=balances.get(row.product_id, Decimal(0)),
                reorder_level=row.reorder_level,
                placement_count=int(row.placement_count),
                mrp=row.mrp,
            )
            for row in rows
        ]

    def placements_for_product(
        self, ctx: AuthContext, product_id: uuid.UUID
    ) -> list[PlacementPath]:
        """Every shelf one part is kept on, each with its full path.

        The answer to "where do I find this" from the Stock list, and the reason a part
        may be placed more than once is worth anything at all.
        """
        ctx.require(Permission.CATALOG_READ)
        rows = self._session.execute(
            text(
                " SELECT s.id AS shelf_id, s.name AS shelf_name, s.sequence_no AS shelf_seq,"
                "        s.row_no, s.column_no,"
                "        r.id AS rack_id, r.name AS rack_name, r.sequence_no AS rack_seq,"
                "        g.id AS godam_id, g.name AS godam_name, g.sequence_no AS godam_seq"
                "   FROM product_placements pl"
                "   JOIN storage_locations s ON s.id = pl.location_id"
                "   JOIN storage_locations r ON r.id = s.parent_id"
                "   JOIN storage_locations g ON g.id = r.parent_id"
                "  WHERE pl.business_id = :business_id AND pl.product_id = :product_id"
                "  ORDER BY g.sequence_no, r.sequence_no, s.row_no, s.column_no"
                "  LIMIT :limit"
            ),
            {
                "business_id": ctx.business_id,
                "product_id": product_id,
                "limit": MAX_SHELF_ITEMS,
            },
        ).all()
        return [
            PlacementPath(
                shelf_id=row.shelf_id,
                shelf_name=row.shelf_name,
                row_no=int(row.row_no),
                column_no=int(row.column_no),
                rack_id=row.rack_id,
                rack_name=row.rack_name,
                godam_id=row.godam_id,
                godam_name=row.godam_name,
                code=format_location_code(
                    godam_sequence_no=int(row.godam_seq),
                    rack_name=row.rack_name,
                    rack_sequence_no=int(row.rack_seq),
                    shelf_sequence_no=int(row.shelf_seq),
                ),
            )
            for row in rows
        ]

    def placements_for_products(
        self, ctx: AuthContext, product_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, list[ProductLocationCode]]:
        """Batch lookup of saved placements for Billing — one query, no N+1 requests."""
        ctx.require(Permission.CATALOG_READ)
        unique_ids = list(dict.fromkeys(product_ids))[:MAX_SHELF_ITEMS]
        if not unique_ids:
            return {}
        rows = self._session.execute(
            text(
                " SELECT pl.product_id,"
                "        s.id AS shelf_id, s.name AS shelf_name, s.sequence_no AS shelf_seq,"
                "        r.id AS rack_id, r.name AS rack_name, r.sequence_no AS rack_seq,"
                "        g.id AS godam_id, g.name AS godam_name, g.sequence_no AS godam_seq"
                "   FROM product_placements pl"
                "   JOIN products pr ON pr.id = pl.product_id AND pr.is_active"
                "   JOIN storage_locations s ON s.id = pl.location_id"
                "   JOIN storage_locations r ON r.id = s.parent_id"
                "   JOIN storage_locations g ON g.id = r.parent_id"
                "  WHERE pl.business_id = :business_id"
                "    AND pl.product_id = ANY(:product_ids)"
                "  ORDER BY pl.product_id, g.sequence_no, r.sequence_no, s.row_no, s.column_no"
            ),
            {
                "business_id": ctx.business_id,
                "product_ids": unique_ids,
            },
        ).all()
        grouped: dict[uuid.UUID, list[ProductLocationCode]] = {}
        for row in rows:
            g_seq = int(row.godam_seq)
            r_seq = int(row.rack_seq)
            s_seq = int(row.shelf_seq)
            grouped.setdefault(row.product_id, []).append(
                ProductLocationCode(
                    shelf_id=row.shelf_id,
                    shelf_name=row.shelf_name,
                    rack_id=row.rack_id,
                    rack_name=row.rack_name,
                    godam_id=row.godam_id,
                    godam_name=row.godam_name,
                    godam_sequence_no=g_seq,
                    rack_sequence_no=r_seq,
                    shelf_sequence_no=s_seq,
                    code=format_location_code(
                        godam_sequence_no=g_seq,
                        rack_name=row.rack_name,
                        rack_sequence_no=r_seq,
                        shelf_sequence_no=s_seq,
                    ),
                )
            )
        return grouped

    def unplaced_products(
        self, ctx: AuthContext, *, limit: int = MAX_SHELF_ITEMS
    ) -> list[PlacedProduct]:
        """Stocked parts that are not on any shelf yet.

        Shown as its own bucket in the location view. Without it the tree would quietly
        omit most of the catalogue on the day the first godam is created, and a screen
        that hides what it does not know about is how parts get lost.

        Excludes:
        - inactive/deleted products (`pr.is_active`), and
        - billing-time new items still waiting in `Inventory -> New items` (open
          `stock_placement` notification with no non-`counter_sale` stock-increasing
          movement), so unregistered billing items are never mixed with registered
          inventory products that simply need a shelf.
        """
        ctx.require(Permission.CATALOG_READ)
        # Identify items still awaiting their first real stock count in `New items`.
        pending_new_candidates = list(
            dict.fromkeys(
                notifications.unresolved_entity_ids(
                    self._session,
                    business_id=ctx.business_id,
                    kind=NotificationKind.STOCK_PLACEMENT,
                    entity_type="product",
                    limit=MAX_TREE_SIZE,
                )
            )
        )
        stocked_candidates = (
            InventoryService(self._session).stocked_product_ids(ctx, pending_new_candidates)
            if pending_new_candidates
            else set()
        )
        waiting_new_ids = [pid for pid in pending_new_candidates if pid not in stocked_candidates]

        rows = self._session.execute(
            text(
                " SELECT pr.id AS product_id, pr.name, pr.sku, pr.reorder_level, pr.mrp"
                "   FROM products pr"
                "  WHERE pr.business_id = :business_id AND pr.is_active"
                "    AND NOT EXISTS ("
                "      SELECT 1 FROM product_placements pl WHERE pl.product_id = pr.id"
                "    )"
                "    AND NOT (pr.id = ANY(CAST(:waiting_new_ids AS uuid[])))"
                "  ORDER BY pr.name ASC"
                "  LIMIT :limit"
            ),
            {
                "business_id": ctx.business_id,
                "waiting_new_ids": waiting_new_ids,
                "limit": min(limit, MAX_SHELF_ITEMS),
            },
        ).all()
        if not rows:
            return []

        balances = {
            row.product_id: row.quantity
            for row in InventoryService(self._session).balances(
                ctx, product_ids=[row.product_id for row in rows], limit=MAX_SHELF_ITEMS
            )
        }
        return [
            PlacedProduct(
                product_id=row.product_id,
                name=row.name,
                sku=row.sku,
                stock_quantity=balances.get(row.product_id, Decimal(0)),
                reorder_level=row.reorder_level,
                placement_count=0,
                mrp=row.mrp,
            )
            for row in rows
        ]

    def awaiting_placement(
        self, ctx: AuthContext, *, limit: int = MAX_SHELF_ITEMS
    ) -> list[PlacedProduct]:
        """Parts typed onto a bill at the counter that still have no address.

        A **narrower** list than `unplaced_products`, and the difference matters. That one
        is every stocked part not on a shelf, which on the day the first godam is created
        is the whole catalogue; this one is the handful the cashier created mid-bill,
        which is the list the owner asked to be shown ("I should get a notification that
        this is the particular stock you have entered at the time in the bill").

        Driven by the open `stock_placement` notifications rather than by a column on the
        product, so the Stock screen and the bell can never disagree about which parts are
        waiting. Which notifications count as open is `notifications`' own question and is
        asked through its service (`CLAUDE.md §4` — that module owns the table); the short
        answer is that **dismissing is not resolving**, so a dismissed prompt leaves the
        part on this list.

        A part that has since been placed is excluded by the `NOT EXISTS` as well as by
        its notification being resolved. Both, because the second is the intent and the
        first is what stays true even if a notification row is ever tidied by hand.
        """
        ctx.require(Permission.CATALOG_READ)
        capped = min(limit, MAX_SHELF_ITEMS)
        waiting = notifications.unresolved_entity_ids(
            self._session,
            business_id=ctx.business_id,
            kind=NotificationKind.STOCK_PLACEMENT,
            entity_type="product",
            limit=capped,
        )
        # An item nobody has added to stock yet is on the Stock area's "New items" list
        # instead (`domain/stockentry/new_items.py`). It arrives here once it has a count.
        waiting = list(InventoryService(self._session).stocked_product_ids(ctx, waiting))
        if not waiting:
            return []

        rows = self._session.execute(
            text(
                " SELECT pr.id AS product_id, pr.name, pr.sku, pr.reorder_level, pr.mrp"
                "   FROM products pr"
                "  WHERE pr.business_id = :business_id"
                "    AND pr.id = ANY(:product_ids)"
                "    AND pr.is_active"
                "    AND NOT EXISTS ("
                "      SELECT 1 FROM product_placements pl WHERE pl.product_id = pr.id"
                "    )"
                "  ORDER BY pr.name ASC"
                "  LIMIT :limit"
            ),
            {
                "business_id": ctx.business_id,
                "product_ids": waiting,
                "limit": capped,
            },
        ).all()
        if not rows:
            return []

        balances = {
            row.product_id: row.quantity
            for row in InventoryService(self._session).balances(
                ctx, product_ids=[row.product_id for row in rows], limit=MAX_SHELF_ITEMS
            )
        }
        return [
            PlacedProduct(
                product_id=row.product_id,
                name=row.name,
                sku=row.sku,
                stock_quantity=balances.get(row.product_id, Decimal(0)),
                reorder_level=row.reorder_level,
                placement_count=0,
                mrp=row.mrp,
            )
            for row in rows
        ]

    # --- writes ---------------------------------------------------------------

    def create(
        self,
        ctx: AuthContext,
        *,
        kind: str,
        parent_id: uuid.UUID | None = None,
        name: str | None = None,
        note: str | None = None,
        row_no: int | None = None,
        column_no: int | None = None,
    ) -> LocationView:
        """Add a godam, a rack or a shelf.

        `name` is optional, and omitting it is the normal case: the owner presses `+`
        and gets `Godam 3`, `Rack 2` or `R2S4`. Supplying one is the
        rename-on-creation shortcut.

        `row_no`/`column_no` apply to a shelf and nothing else. Omit both and the shelf
        goes below the rack's last one; name a cell and it lands
        exactly there, or is refused if something is already in it.
        """
        ctx.require(Permission.CATALOG_WRITE)
        if kind not in KINDS:
            raise ValidationFailed({"kind": "Choose a godam, a rack or a shelf."})

        expected_parent = PARENT_KIND[kind]
        # Only a shelf's default name reads this; see `_default_name`.
        parent_no = 0
        if expected_parent is None:
            if parent_id is not None:
                raise ValidationFailed({"parent_id": "A godam is not inside anything."})
            parent_kind: str | None = None
        else:
            if parent_id is None:
                raise ValidationFailed(
                    {"parent_id": f"Choose which {KIND_LABEL[expected_parent].lower()} this is in."}
                )
            parent = self._require_location(ctx, parent_id)
            if parent.kind != expected_parent:
                raise ValidationFailed(
                    {
                        "parent_id": (
                            f"A {KIND_LABEL[kind].lower()} goes inside a "
                            f"{KIND_LABEL[expected_parent].lower()}."
                        )
                    }
                )
            parent_kind = parent.kind
            parent_no = parent.sequence_no

        explicit_cell = self._validate_requested_cell(
            kind, row_no=row_no, column_no=column_no, parent_id=parent_id
        )
        cleaned_note = self._validate_note(note)

        row = None
        for attempt in range(SEQUENCE_RETRIES):
            sequence_no = self._next_sequence(ctx, parent_id)
            # Recomputed inside the loop, not outside it: if this attempt lost the race
            # for a sequence number it may well have lost the auto-assigned cell too,
            # and re-reading is the whole point of retrying.
            cell = (
                explicit_cell
                if explicit_cell is not None
                else self._next_cell(parent_id)
                if kind == GRID_KIND
                else None
            )
            display = (
                _clean(name)
                if name
                else _default_name(kind, sequence_no=sequence_no, rack_no=parent_no)
            )
            normalized = self._validate_name(display, kind=kind)
            self._refuse_duplicate_name(ctx, parent_id=parent_id, normalized=normalized)
            try:
                # A SAVEPOINT, so losing the race rolls back only this insert. Without
                # it the failure would poison the whole transaction and the retry would
                # have nothing left to run in.
                with self._session.begin_nested():
                    row = self._session.execute(
                        text(
                            " INSERT INTO storage_locations"
                            "   (id, business_id, kind, parent_id, parent_kind, name,"
                            "    normalized_name, sequence_no, row_no, column_no, note,"
                            "    created_by_user_id)"
                            " VALUES (:id, :business_id, :kind, :parent_id, :parent_kind,"
                            "         :name, :normalized, :sequence_no, :row_no, :column_no,"
                            "         :note, :user_id)"
                            " RETURNING id, kind, parent_id, name, sequence_no, row_no,"
                            "           column_no, note"
                        ),
                        {
                            "id": uuid.uuid4(),
                            "business_id": ctx.business_id,
                            "kind": kind,
                            "parent_id": parent_id,
                            "parent_kind": parent_kind,
                            "name": display,
                            "normalized": normalized,
                            "sequence_no": sequence_no,
                            "row_no": cell[0] if cell is not None else None,
                            "column_no": cell[1] if cell is not None else None,
                            "note": cleaned_note,
                            "user_id": ctx.user_id,
                        },
                    ).first()
                break
            except IntegrityError:
                # Somebody else took this number, this name or this cell between the read
                # above and the insert. Three indexes can raise this and they need
                # different answers, so the cell — the only one the caller chose
                # explicitly — is re-checked rather than guessed at.
                #
                # Deliberately **not** read off the constraint name: that couples this
                # service to Postgres' error payload, and the question "is that square
                # taken?" is answerable directly. The extra SELECT only ever runs on this
                # rare failure path.
                #
                # Asking the cell first matters. Converting *every* failure into "there
                # is already a shelf there" would report a position clash to somebody who
                # merely lost a race for a sequence number, and retrying *every* failure
                # would silently move a shelf the caller asked to put in one exact square
                # — which misfiles every part later placed on it. The savepoint above is
                # what leaves the session usable for both.
                if explicit_cell is not None:
                    self._refuse_occupied_cell(
                        parent_id=parent_id,
                        row_no=explicit_cell[0],
                        column_no=explicit_cell[1],
                    )
                # The square is free, so this was a name or sequence collision: re-read
                # and take the next number. On the last attempt let it surface rather
                # than looping.
                if attempt == SEQUENCE_RETRIES - 1:
                    raise
        assert row is not None

        after: dict[str, object] = {
            "kind": kind,
            "name": display,
            "parent_id": str(parent_id or ""),
        }
        if row.row_no is not None:
            after["cell"] = f"{row.row_no}-{row.column_no}"
        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.LOCATION_CREATED,
            entity_type="storage_location",
            entity_id=row.id,
            after=after,
        )
        return LocationView(
            id=row.id,
            kind=row.kind,
            parent_id=row.parent_id,
            name=row.name,
            sequence_no=row.sequence_no,
            row_no=row.row_no,
            column_no=row.column_no,
            note=row.note,
            child_count=0,
            item_count=0,
        )

    def rename(self, ctx: AuthContext, location_id: uuid.UUID, *, name: str) -> LocationView:
        """Call it what the shop calls it.

        Renaming changes nothing else — not `sequence_no`, not the cell, not the default
        name the *next* sibling will get. "Godam 2" becoming "Main store" must not free
        the number for reuse, or two places end up answering to one name in the owner's
        head.
        """
        ctx.require(Permission.CATALOG_WRITE)
        before = self._require_location(ctx, location_id)
        display = _clean(name)
        normalized = self._validate_name(display, kind=before.kind)
        self._refuse_duplicate_name(
            ctx, parent_id=before.parent_id, normalized=normalized, excluding=location_id
        )
        return self._update(
            ctx,
            location_id,
            sql=(
                " UPDATE storage_locations"
                "    SET name = :name, normalized_name = :normalized, updated_at = now()"
                "  WHERE id = :id AND business_id = :business_id"
                " RETURNING id, kind, parent_id, name, sequence_no, row_no, column_no, note"
            ),
            params={"name": display, "normalized": normalized},
            before={"name": before.name},
            after={"name": display},
        )

    def move_shelf(
        self, ctx: AuthContext, location_id: uuid.UUID, *, row_no: int, column_no: int
    ) -> LocationView:
        """Put a shelf in a different cell of the same rack.

        The grid is a map of a physical rack, and a shop rearranges one. Moving is a
        change of **address only**: the parts on the shelf, their stock and their history
        are untouched, which is exactly why it can be an ordinary edit rather than an
        unplace-and-replace of everything on it.

        Confined to the same rack on purpose. Moving a shelf to another rack would
        silently relocate every part on it — a different and much larger claim about the
        shop than "this shelf is one square further along", and one the owner should make
        by placing the parts where they actually are.
        """
        ctx.require(Permission.CATALOG_WRITE)
        before = self._require_location(ctx, location_id)
        if before.kind != GRID_KIND:
            raise ValidationFailed({"location_id": "Only a shelf sits in a position."})
        self._validate_coordinate(row_no=row_no, column_no=column_no)
        if (row_no, column_no) == (before.row_no, before.column_no):
            # Already there. Returned rather than refused — a drag that ends where it
            # started is not a mistake worth a message.
            return before
        self._refuse_occupied_cell(parent_id=before.parent_id, row_no=row_no, column_no=column_no)
        return self._update(
            ctx,
            location_id,
            sql=(
                " UPDATE storage_locations"
                "    SET row_no = :row_no, column_no = :column_no, updated_at = now()"
                "  WHERE id = :id AND business_id = :business_id"
                " RETURNING id, kind, parent_id, name, sequence_no, row_no, column_no, note"
            ),
            params={"row_no": row_no, "column_no": column_no},
            before={"cell": f"{before.row_no}-{before.column_no}"},
            after={"cell": f"{row_no}-{column_no}"},
        )

    def set_note(
        self, ctx: AuthContext, location_id: uuid.UUID, *, note: str | None
    ) -> LocationView:
        """The owner's own reminder of which place this is.

        An empty string clears it. Stored as `NULL` rather than `''` so "no note" is one
        state and not two.
        """
        ctx.require(Permission.CATALOG_WRITE)
        before = self._require_location(ctx, location_id)
        cleaned = self._validate_note(note)
        return self._update(
            ctx,
            location_id,
            sql=(
                " UPDATE storage_locations SET note = :note, updated_at = now()"
                "  WHERE id = :id AND business_id = :business_id"
                " RETURNING id, kind, parent_id, name, sequence_no, row_no, column_no, note"
            ),
            params={"note": cleaned},
            before={"note": before.note},
            after={"note": cleaned},
        )

    def delete(self, ctx: AuthContext, location_id: uuid.UUID) -> None:
        """Remove an empty godam, rack or shelf.

        **Refused while anything is inside it**, with the counts in `details` so the
        screen can say which. The alternative — cascading, or detaching the children —
        loses the arrangement of a whole building to one mis-click, and a part whose
        shelf has vanished is a part nobody can find.

        A real delete rather than a deactivation, unlike `mechanics`. Nothing references
        a location once it is empty, by definition, and the row carries no history worth
        keeping: `R4` added by mistake should go away, not linger deactivated in a
        list the owner has to learn to ignore. The audit row records that it existed.
        """
        ctx.require(Permission.CATALOG_WRITE)
        before = self._require_location(ctx, location_id)

        counts = self._session.execute(
            text(
                " SELECT (SELECT count(*) FROM storage_locations c"
                "          WHERE c.parent_id = :id) AS child_count,"
                "        (SELECT count(*) FROM product_placements p"
                "           JOIN products pr ON pr.id = p.product_id AND pr.is_active"
                "          WHERE p.location_id = :id) AS item_count"
            ),
            {"id": location_id},
        ).first()
        assert counts is not None
        if counts.child_count or counts.item_count:
            raise LocationNotEmpty(
                child_count=int(counts.child_count), item_count=int(counts.item_count)
            )

        # Only deleted parts can be left here, and nobody can see them to move them. One
        # that is restored later comes back without a shelf.
        self._session.execute(
            text(
                "DELETE FROM product_placements"
                " WHERE location_id = :id AND business_id = :business_id"
            ),
            {"id": location_id, "business_id": ctx.business_id},
        )
        self._session.execute(
            text("DELETE FROM storage_locations WHERE id = :id AND business_id = :business_id"),
            {"id": location_id, "business_id": ctx.business_id},
        )
        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.LOCATION_DELETED,
            entity_type="storage_location",
            entity_id=location_id,
            before={"kind": before.kind, "name": before.name},
        )

    def place(self, ctx: AuthContext, *, product_id: uuid.UUID, location_id: uuid.UUID) -> None:
        """Record that a part is kept on a shelf.

        Idempotent by `ON CONFLICT DO NOTHING`: a double-click, or two people tidying
        the same shelf, is one fact and not an error for whoever clicked second. Moving a
        part is `place` on the new shelf and `unplace` on the old — never an update, so a
        half-finished move leaves the part findable in both places rather than neither.
        """
        ctx.require(Permission.CATALOG_WRITE)
        shelf = self._require_location(ctx, location_id)
        if shelf.kind != GRID_KIND:
            raise ValidationFailed({"location_id": "Items go on a shelf."})

        product = self._session.execute(
            text(
                "SELECT id, name, is_active FROM products"
                " WHERE id = :id AND business_id = :business_id"
            ),
            {"id": product_id, "business_id": ctx.business_id},
        ).first()
        if product is None:
            raise NotFound("product")
        if not product.is_active:
            # Refused rather than silently allowed: putting a withdrawn part on a shelf
            # is almost always the wrong product picked from a search.
            raise ValidationFailed({"product_id": "That item is no longer stocked."})

        inserted = self._session.execute(
            text(
                " INSERT INTO product_placements"
                "   (id, business_id, product_id, location_id, location_kind,"
                "    created_by_user_id)"
                " VALUES (:id, :business_id, :product_id, :location_id, 'shelf', :user_id)"
                " ON CONFLICT (product_id, location_id) DO NOTHING"
                " RETURNING id"
            ),
            {
                "id": uuid.uuid4(),
                "business_id": ctx.business_id,
                "product_id": product_id,
                "location_id": location_id,
                "user_id": ctx.user_id,
            },
        ).first()
        if inserted is None:
            # Already there. Not an error, and not an audit row either — nothing
            # changed, and an audit trail that records non-events is one nobody reads.
            return

        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.PRODUCT_PLACED,
            entity_type="product_placement",
            entity_id=inserted.id,
            after={
                "product_id": str(product_id),
                "product_name": product.name,
                "location_id": str(location_id),
                "location_name": shelf.name,
            },
        )

        # The part now has an address, so the "where is this kept?" prompt raised when it
        # was typed onto a bill is genuinely **answered** — not dismissed. That
        # distinction is the whole point of the notification lifecycle
        # (`infra/db/enums.py: NotificationStatus`): only the code that performs the fix
        # may write `resolved`, and this is that code. A no-op when there was no open
        # prompt, which is the normal case for a part the owner filed deliberately.
        #
        # Not for an item created while billing that has never been added to stock: its
        # open prompt is what keeps it on the "New items" list, and a shelf does not
        # answer "how many are there?".
        if not InventoryService(self._session).stocked_product_ids(ctx, [product_id]):
            return
        notifications.resolve_for_entity(
            self._session,
            business_id=ctx.business_id,
            kind=NotificationKind.STOCK_PLACEMENT,
            entity_id=product_id,
        )

    def unplace(self, ctx: AuthContext, *, product_id: uuid.UUID, location_id: uuid.UUID) -> None:
        """Take a part off a shelf. Leaves the part, its stock and its history alone."""
        ctx.require(Permission.CATALOG_WRITE)
        removed = self._session.execute(
            text(
                " DELETE FROM product_placements"
                "  WHERE business_id = :business_id AND product_id = :product_id"
                "    AND location_id = :location_id"
                " RETURNING id"
            ),
            {
                "business_id": ctx.business_id,
                "product_id": product_id,
                "location_id": location_id,
            },
        ).first()
        if removed is None:
            raise NotFound("placement")

        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.PRODUCT_UNPLACED,
            entity_type="product_placement",
            entity_id=removed.id,
            before={"product_id": str(product_id), "location_id": str(location_id)},
        )

    def require_shelf(self, ctx: AuthContext, location_id: uuid.UUID) -> LocationView:
        """Public check that `location_id` exists in this business and is a shelf."""
        ctx.require(Permission.CATALOG_READ)
        view = self._require_location(ctx, location_id)
        if view.kind != GRID_KIND:
            raise ValidationFailed({"location_id": "Only a shelf can hold items."})
        return view

    # --- internals ------------------------------------------------------------

    def _require_location(self, ctx: AuthContext, location_id: uuid.UUID) -> LocationView:
        """Fetch one location, scoped to the tenant.

        `404` for another business's row rather than `403` — existence is never leaked
        (`CLAUDE.md §6`). The counts are not needed by the callers of this helper, so
        they are zero rather than a second query per call.
        """
        row = self._session.execute(
            text(
                "SELECT id, kind, parent_id, name, sequence_no, row_no, column_no, note"
                "  FROM storage_locations"
                " WHERE id = :id AND business_id = :business_id"
            ),
            {"id": location_id, "business_id": ctx.business_id},
        ).first()
        if row is None:
            raise NotFound("storage_location")
        return LocationView(
            id=row.id,
            kind=row.kind,
            parent_id=row.parent_id,
            name=row.name,
            sequence_no=row.sequence_no,
            row_no=row.row_no,
            column_no=row.column_no,
            note=row.note,
            child_count=0,
            item_count=0,
        )

    def _next_sequence(self, ctx: AuthContext, parent_id: uuid.UUID | None) -> int:
        """`max + 1` among siblings, counting from one.

        Deliberately not `count + 1`: after deleting `Rack 2` of three, `count + 1`
        would propose `3`, which is taken, and the unique index would reject the insert
        in front of somebody who pressed `+` on a perfectly ordinary rack.
        """
        row = self._session.execute(
            text(
                "SELECT coalesce(max(sequence_no), 0) + 1 AS next"
                "  FROM storage_locations"
                " WHERE business_id = :business_id"
                "   AND parent_id IS NOT DISTINCT FROM :parent_id"
            ),
            {"business_id": ctx.business_id, "parent_id": parent_id},
        ).first()
        assert row is not None
        return int(row.next)

    def _next_cell(self, parent_id: uuid.UUID | None) -> tuple[int, int]:
        """Where a shelf goes when the caller did not say: below the last one.

        A rack is one column and its shelves are the rows of it (owner request,
        2026-12-23), so the column is always 1. An empty rack starts at `1-1`.

        `max + 1` rather than a count, for the same reason as `_next_sequence`: after a
        shelf in the middle is removed, a count would propose a row still occupied.
        """
        row = self._session.execute(
            text(
                " SELECT coalesce(max(row_no), 0) + 1 AS row_no FROM storage_locations"
                "  WHERE parent_id = :parent_id AND kind = 'shelf'"
            ),
            {"parent_id": parent_id},
        ).first()
        assert row is not None
        return int(row.row_no), 1

    def _validate_requested_cell(
        self,
        kind: str,
        *,
        row_no: int | None,
        column_no: int | None,
        parent_id: uuid.UUID | None,
    ) -> tuple[int, int] | None:
        """Check a caller-supplied cell, or establish that there isn't one.

        Returns the validated cell, or `None` when the caller left it to the server —
        which is both "this is a shelf, place it for me" and "this is a godam or a rack
        and has no cell at all". The two are distinguished by `kind` at the call site,
        because only one of them then asks `_next_cell` for an answer.
        """
        if kind != GRID_KIND:
            if row_no is not None or column_no is not None:
                raise ValidationFailed(
                    {"row_no": f"A {KIND_LABEL[kind].lower()} does not sit in a position."}
                )
            return None
        if row_no is None and column_no is None:
            return None
        if row_no is None or column_no is None:
            # Half a coordinate is not a position. `ck_storage_locations__grid` would
            # refuse it anyway; this says which half is missing.
            raise ValidationFailed({"row_no": "Give both a row and a column."})
        self._validate_coordinate(row_no=row_no, column_no=column_no)
        self._refuse_occupied_cell(parent_id=parent_id, row_no=row_no, column_no=column_no)
        return row_no, column_no

    def _validate_coordinate(self, *, row_no: int, column_no: int) -> None:
        if row_no < 1 or column_no < 1:
            raise ValidationFailed({"row_no": "Rows and columns are counted from one."})
        if row_no > MAX_GRID_COORDINATE or column_no > MAX_GRID_COORDINATE:
            raise ValidationFailed(
                {"row_no": f"Use {MAX_GRID_COORDINATE} rows and columns or fewer."}
            )

    def _refuse_occupied_cell(
        self, *, parent_id: uuid.UUID | None, row_no: int, column_no: int
    ) -> None:
        """One shelf per square.

        `uq_storage_locations__shelf_cell` is the guarantee; this is what turns it into a
        sentence the owner can act on. The index still catches the race between two
        people filling the same square at once, and `create` maps that back to this same
        message.
        """
        clash = self._session.execute(
            text(
                "SELECT id FROM storage_locations"
                " WHERE parent_id = :parent_id AND kind = 'shelf'"
                "   AND row_no = :row_no AND column_no = :column_no"
            ),
            {"parent_id": parent_id, "row_no": row_no, "column_no": column_no},
        ).first()
        if clash is not None:
            raise ValidationFailed({"row_no": "There is already a shelf in that position."})

    def _validate_name(self, display: str, *, kind: str) -> str:
        if not display:
            raise ValidationFailed({"name": f"Give this {KIND_LABEL[kind].lower()} a name."})
        if len(display) > MAX_NAME_LENGTH:
            raise ValidationFailed({"name": f"Use {MAX_NAME_LENGTH} characters or fewer."})
        normalized = normalize_name(display)
        if not normalized or not any(character.isalnum() for character in normalized):
            # Punctuation survives `normalize_name`, so `...` would otherwise become a
            # permanent nameless shelf. Same rule, and same reason, as `mechanics`.
            raise ValidationFailed({"name": f"Give this {KIND_LABEL[kind].lower()} a name."})
        return normalized

    def _validate_note(self, note: str | None) -> str | None:
        if note is None:
            return None
        cleaned = note.strip()
        if not cleaned:
            return None
        if len(cleaned) > MAX_NOTE_LENGTH:
            raise ValidationFailed({"note": f"Use {MAX_NOTE_LENGTH} characters or fewer."})
        return cleaned

    def _refuse_duplicate_name(
        self,
        ctx: AuthContext,
        *,
        parent_id: uuid.UUID | None,
        normalized: str,
        excluding: uuid.UUID | None = None,
    ) -> None:
        """Two shelves on one rack must not answer to the same name.

        The unique index is the guarantee; this is what turns it into a sentence the
        owner can act on instead of a database error. Checked before the write, and the
        index still catches the race between two people adding `R5` at once.
        """
        clash = self._session.execute(
            text(
                "SELECT id FROM storage_locations"
                " WHERE business_id = :business_id"
                "   AND parent_id IS NOT DISTINCT FROM :parent_id"
                "   AND normalized_name = :normalized"
                # `CAST(... AS uuid)`, not `:excluding::uuid`. SQLAlchemy's `text()`
                # reads `::` as an escaped colon rather than a Postgres cast, so the
                # second form reaches the server as a literal `:excluding` and fails
                # with a syntax error — caught by `tests/api/test_locations.py`, which
                # is the kind of defect only a real database can report.
                "   AND (CAST(:excluding AS uuid) IS NULL"
                "        OR id <> CAST(:excluding AS uuid))"
            ),
            {
                "business_id": ctx.business_id,
                "parent_id": parent_id,
                "normalized": normalized,
                "excluding": excluding,
            },
        ).first()
        if clash is not None:
            raise ValidationFailed({"name": "Something here already has that name."})

    def _update(
        self,
        ctx: AuthContext,
        location_id: uuid.UUID,
        *,
        sql: str,
        params: dict[str, object],
        before: dict[str, object],
        after: dict[str, object],
    ) -> LocationView:
        """The shared tail of `rename`, `move_shelf` and `set_note` — write, audit,
        return."""
        row = self._session.execute(
            text(sql), {**params, "id": location_id, "business_id": ctx.business_id}
        ).first()
        assert row is not None
        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.LOCATION_UPDATED,
            entity_type="storage_location",
            entity_id=location_id,
            before=before,
            after=after,
        )
        return LocationView(
            id=row.id,
            kind=row.kind,
            parent_id=row.parent_id,
            name=row.name,
            sequence_no=row.sequence_no,
            row_no=row.row_no,
            column_no=row.column_no,
            note=row.note,
            child_count=0,
            item_count=0,
        )
