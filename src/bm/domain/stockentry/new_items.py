"""Items created while billing — sold first, added to stock afterwards.

The owner's request (2026-12-23): typing a part the shop has never listed puts it on the
bill **at once**, with nothing to fill in, and the Stock area keeps those parts in a list
of their own until each is added to stock, one by one.

Four operations, in the order they happen:

1. `create` — the product exists, with no price, no minimum and **no stock**, because
   nobody has said any of those things yet.
2. `prepare_for_sale` — called only after a finalisation was refused. Gives the item the
   price typed on the bill and records *the pieces being sold*, so the sale that follows
   is an ordinary one.
3. `waiting` — the list the Stock area shows.
4. `add_to_stock` — the real count, price and minimum. This is what ends the waiting.

## Why the pieces sold are recorded instead of overselling

A part being handed over the counter was in the shop; the ledger simply never knew. So
the missing arrival is written down — as a movement, audited, for exactly the shortage —
rather than letting the balance go negative or marking the sale as an authorised oversell,
which would be a different and untrue statement. Invariant 5 is therefore intact: nothing
here lets a part that **has** been counted be sold below its count, and the finalisation
transaction (invariant 6) knows nothing about any of this.

## What "waiting" means, and why no column records it

An item is waiting when it has an open `stock_placement` notification **and** the ledger
holds no stock-increasing movement for it other than the ones `prepare_for_sale` wrote.
It is derived from the ledger, so a purchase receipt, the stock sheet or a correction ends
the waiting as surely as `add_to_stock` does, and there is no flag to forget to clear.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import Session

from bm.domain.audit import service as audit
from bm.domain.audit.service import AuditAction
from bm.domain.auth.permissions import Permission
from bm.domain.catalog.service import CatalogService, ProductView
from bm.domain.inventory.service import (
    COUNTER_SALE_SOURCE,
    InventoryService,
    MovementRequest,
)
from bm.domain.locations.service import LocationService
from bm.domain.notifications import service as notifications
from bm.domain.shared.context import AuthContext
from bm.domain.shared.errors import ProductInactive, ValidationFailed
from bm.domain.shared.money import ZERO, assert_not_negative, assert_scale_within, parse_decimal
from bm.domain.shared.quantity import validate_quantity
from bm.domain.stockentry.service import SOURCE_TYPE
from bm.infra.db.enums import MovementReason, NotificationKind, NotificationSeverity

#: `NOS` ("Numbers") — what auto spares are counted in, and integer-only.
NEW_ITEM_UNIT = "NOS"

#: Open prompts considered. Generous: it also counts items that only need a shelf.
MAX_WAITING = 1000


@dataclass(frozen=True, slots=True)
class SaleLine:
    """One line of the bill about to be finalised."""

    product_id: uuid.UUID
    quantity: object
    unit_price: object


@dataclass(frozen=True, slots=True)
class WaitingItem:
    product_id: uuid.UUID
    name: str
    #: Zero until a price has been typed on a bill.
    selling_price: Decimal
    #: Pieces sold on bills so far, net of cancelled ones.
    quantity_sold: Decimal
    #: What the ledger holds now. Usually zero.
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class AddedToStock:
    product_id: uuid.UUID
    quantity_added: Decimal
    quantity_after: Decimal


class NewItemService:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._catalog = CatalogService(session)
        self._inventory = InventoryService(session)

    # --- on the bill ----------------------------------------------------------

    def create(self, ctx: AuthContext, *, name: str) -> tuple[ProductView, bool]:
        """Create the item a cashier typed. Returns it and whether it awaits stock.

        **Idempotent on the name.** A retry whose first reply was lost, or a second
        counter typing the same part, finds the one already there instead of making
        another spelling of it.
        """
        self._require_create(ctx)
        clean = name.strip()
        if not clean:
            raise ValidationFailed({"name": "Type the item name."})

        matches = self._catalog.find_by_exact_name(ctx, clean)
        active = [match for match in matches if match[2]]
        if len(active) > 1:
            raise ValidationFailed(
                {"name": f"More than one product is called {clean!r}. Pick one from the list."}
            )
        if active:
            product_id = active[0][0]
            return self._catalog.get(ctx, product_id), product_id in self._waiting_ids(ctx)
        if matches:
            # Deleted on purpose by somebody; a new twin would undo that quietly.
            raise ProductInactive(
                f"{clean!r} was deleted from stock. Restore it from Deleted items first."
            )

        if ctx.has(Permission.CATALOG_WRITE):
            # A business created after migration 0016 may have no units yet.
            self._catalog.ensure_default_units(ctx)
        view = self._catalog.create_product(
            ctx,
            name=clean,
            unit_code=NEW_ITEM_UNIT,
            # Unknown, not free: the price is typed in the bill's own Price cell, and
            # `prepare_for_sale` carries it here. No minimum either, so an item nobody
            # has counted cannot be reported as "running low".
            default_selling_price="0",
        )
        notifications.notify_once(
            self._session,
            business_id=ctx.business_id,
            kind=NotificationKind.STOCK_PLACEMENT,
            severity=NotificationSeverity.INFO,
            title=f"New item from billing: {view.name}",
            body=(
                f"{view.name} was created on a bill and is not in stock yet. "
                "Open Stock, then New items, to add it."
            ),
            entity_type="product",
            entity_id=view.id,
        )
        return view, True

    def prepare_for_sale(self, ctx: AuthContext, lines: list[SaleLine]) -> list[uuid.UUID]:
        """Make the waiting items among `lines` sellable. Returns the ones it changed.

        Anything that is not waiting is left strictly alone, so passing the whole bill is
        safe: an ordinary part that is short stays short and is still refused.

        Tops stock up **to** the quantity needed rather than adding it, under the balance
        lock, so calling twice for one bill records the pieces once. The price is set only
        while it has never been set, and needs no more than the permission that created
        the item; recording stock additionally needs `inventory.adjust`, so a cashier
        without it is still stopped at finalisation exactly as before.
        """
        self._require_create(ctx)
        branch_id = ctx.requires_branch
        waiting = self._waiting_ids(ctx)

        required: dict[uuid.UUID, Decimal] = {}
        prices: dict[uuid.UUID, Decimal] = {}
        for index, line in enumerate(lines):
            if line.product_id not in waiting:
                continue
            quantity = validate_quantity(
                parse_decimal(line.quantity, field_name=f"lines[{index}].quantity"),
                self._catalog.unit_spec_for(line.product_id),
                field_name=f"lines[{index}].quantity",
            )
            required[line.product_id] = required.get(line.product_id, ZERO) + quantity
            prices[line.product_id] = parse_decimal(
                line.unit_price, field_name=f"lines[{index}].unit_price"
            )
        if not required:
            return []

        changed: set[uuid.UUID] = set()
        shortfalls = {}
        if ctx.has(Permission.INVENTORY_ADJUST):
            check = self._inventory.lock_and_check(
                business_id=ctx.business_id, branch_id=branch_id, required=required
            )
            shortfalls = {s.product_id: s for s in check.shortfalls}

        for product_id, price in prices.items():
            if price > ZERO and self._catalog.set_first_price(ctx, product_id, price):
                changed.add(product_id)

        if shortfalls:
            self._inventory.apply_movements(
                ctx,
                branch_id=branch_id,
                movements=[
                    MovementRequest(
                        product_id=product_id,
                        quantity=shortfall.requested - shortfall.available,
                        reason=MovementReason.ADJUSTMENT_INCREASE,
                        source_type=COUNTER_SALE_SOURCE,
                        source_id=uuid.uuid4(),
                    )
                    for product_id, shortfall in shortfalls.items()
                ],
            )
            for product_id, shortfall in shortfalls.items():
                changed.add(product_id)
                audit.record_for(
                    self._session,
                    ctx,
                    action=AuditAction.INVENTORY_ADJUSTED,
                    entity_type="product",
                    entity_id=product_id,
                    reason="New item sold before it was added to stock",
                    before={"quantity": format(shortfall.available, "f")},
                    after={
                        "quantity": format(shortfall.requested, "f"),
                        "source_type": COUNTER_SALE_SOURCE,
                    },
                )
        return sorted(changed)

    # --- in the Stock area ----------------------------------------------------

    def waiting(self, ctx: AuthContext) -> list[WaitingItem]:
        """Items created while billing that nobody has added to stock yet, newest first."""
        ctx.require(Permission.CATALOG_READ)
        ids = self._waiting_ids(ctx)
        if not ids:
            return []
        sold = self._inventory.net_sold(ctx, ids)
        items: list[WaitingItem] = []
        for product_id in ids:
            view = self._catalog.get(ctx, product_id)
            if not view.is_active:
                continue
            items.append(
                WaitingItem(
                    product_id=product_id,
                    name=view.name,
                    selling_price=view.default_selling_price,
                    quantity_sold=sold.get(product_id, ZERO),
                    quantity=view.branch_quantity if view.branch_quantity is not None else ZERO,
                )
            )
        return items

    def add_to_stock(
        self,
        ctx: AuthContext,
        product_id: uuid.UUID,
        *,
        price: object,
        min_qty: object,
        stock_qty: object,
    ) -> AddedToStock:
        """Record what is on the shelf for one waiting item.

        Addressed by **id**, unlike a sheet row: the person pressed the button on this
        item, so there is no name to resolve. `stock_qty` is added, never assigned.
        """
        ctx.require(Permission.CATALOG_WRITE)
        ctx.require(Permission.INVENTORY_ADJUST)
        branch_id = ctx.requires_branch

        # A cross-tenant or unknown id is a 404 before anything is said about it.
        view = self._catalog.get(ctx, product_id)
        if not view.is_active:
            raise ProductInactive(f"{view.name} was deleted from stock.")
        clean_price = assert_not_negative(
            assert_scale_within(
                parse_decimal(price, field_name="price"), max_places=4, field_name="price"
            ),
            field_name="price",
        )
        clean_min = assert_not_negative(
            assert_scale_within(
                parse_decimal(min_qty, field_name="min_qty"), max_places=3, field_name="min_qty"
            ),
            field_name="min_qty",
        )
        incoming = parse_decimal(stock_qty, field_name="stock_qty")
        if incoming <= ZERO:
            raise ValidationFailed({"stock_qty": "Enter how many you have, above zero."})
        validate_quantity(incoming, self._catalog.unit_spec_for(product_id), field_name="stock_qty")

        # Locked first, asked second: two counters adding the same item at once must end
        # with one count, and only a check made under the lock can promise that.
        check = self._inventory.lock_and_check(
            business_id=ctx.business_id, branch_id=branch_id, required={product_id: incoming}
        )
        if product_id not in self._waiting_ids(ctx):
            raise ValidationFailed({"product_id": f"{view.name} is already in stock."})
        before = check.locked_quantities.get(product_id, ZERO)

        self._catalog.update_product(
            ctx, product_id, default_selling_price=clean_price, reorder_level=clean_min
        )
        movement_ids = self._inventory.apply_movements(
            ctx,
            branch_id=branch_id,
            movements=[
                MovementRequest(
                    product_id=product_id,
                    quantity=incoming,
                    reason=MovementReason.OPENING,
                    source_type=SOURCE_TYPE,
                    source_id=uuid.uuid4(),
                )
            ],
        )
        after = self._inventory.balance_for(branch_id=branch_id, product_id=product_id)
        audit.record_for(
            self._session,
            ctx,
            action=AuditAction.INVENTORY_ADJUSTED,
            entity_type="product",
            entity_id=product_id,
            reason="New item from billing added to stock",
            before={"quantity": format(before, "f")},
            after={
                "quantity": format(after, "f"),
                "quantity_added": format(incoming, "f"),
                "price": format(clean_price, "f"),
                "min_qty": format(clean_min, "f"),
                "source_type": SOURCE_TYPE,
                "movement_id": str(movement_ids[0]),
            },
        )

        # The first question is answered. What is left is where the item is kept, unless
        # it already has a shelf.
        notifications.resolve_for_entity(
            self._session,
            business_id=ctx.business_id,
            kind=NotificationKind.STOCK_PLACEMENT,
            entity_id=product_id,
        )
        if not LocationService(self._session).placements_for_product(ctx, product_id):
            notifications.notify_once(
                self._session,
                business_id=ctx.business_id,
                kind=NotificationKind.STOCK_PLACEMENT,
                severity=NotificationSeverity.INFO,
                title=f"Where is {view.name} kept?",
                body=(
                    f"{view.name} is in stock now and is not on any shelf yet. "
                    "Open Stock to put it in a godam, rack and shelf."
                ),
                entity_type="product",
                entity_id=product_id,
            )
        return AddedToStock(product_id=product_id, quantity_added=incoming, quantity_after=after)

    # --- helpers --------------------------------------------------------------

    @staticmethod
    def _require_create(ctx: AuthContext) -> None:
        """Either permission creates (Decision B), as in `CatalogService.create_product`."""
        if not (ctx.has(Permission.CATALOG_CREATE) or ctx.has(Permission.CATALOG_WRITE)):
            ctx.require(Permission.CATALOG_CREATE)

    def _waiting_ids(self, ctx: AuthContext) -> list[uuid.UUID]:
        """See the module docstring for the definition. Newest first, no repeats."""
        raised = list(
            dict.fromkeys(
                notifications.unresolved_entity_ids(
                    self._session,
                    business_id=ctx.business_id,
                    kind=NotificationKind.STOCK_PLACEMENT,
                    entity_type="product",
                    limit=MAX_WAITING,
                )
            )
        )
        stocked = self._inventory.stocked_product_ids(ctx, raised)
        return [product_id for product_id in raised if product_id not in stocked]
