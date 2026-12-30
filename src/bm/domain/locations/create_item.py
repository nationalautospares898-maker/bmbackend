"""Create a canonical product with initial stock and place it on a shelf atomically.

Reuses `CatalogService`, `InventoryService` (`apply_movements` for opening stock > 0, or
`ensure_zero_balance` when 0 so no artificial movement is written), and
`LocationService.place` inside the caller's single `WriteSession` transaction so a
failure in any step leaves zero partial state.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import Session

from bm.domain.audit import service as audit
from bm.domain.audit.service import AuditAction
from bm.domain.auth.permissions import Permission
from bm.domain.catalog.service import CatalogService
from bm.domain.inventory.service import InventoryService, MovementRequest
from bm.domain.locations.service import LocationService
from bm.domain.shared.context import AuthContext
from bm.domain.shared.errors import ProductInactive, ValidationFailed
from bm.domain.shared.money import (
    ZERO,
    assert_not_negative,
    assert_scale_within,
    parse_decimal,
)
from bm.infra.db.enums import MovementReason

DEFAULT_UNIT_CODE = "PCS"


@dataclass(frozen=True, slots=True)
class ShelfItemCreated:
    product_id: uuid.UUID
    name: str
    sku: str | None
    unit_code: str
    default_selling_price: Decimal
    mrp: Decimal | None
    stock_quantity: Decimal
    reorder_level: Decimal | None
    location_id: uuid.UUID
    code: str


def _parse_whole_non_negative(
    raw: object,
    *,
    field_name: str,
    empty_message: str,
) -> Decimal:
    if raw is None or str(raw).strip() == "":
        raise ValidationFailed({field_name: empty_message})
    parsed = assert_not_negative(
        parse_decimal(raw, field_name=field_name),
        field_name=field_name,
    )
    if parsed != parsed.to_integral_value():
        raise ValidationFailed({field_name: "Enter a whole number (0 or above)."})
    return parsed.quantize(Decimal("1"))


def create_product_on_shelf(
    session: Session,
    ctx: AuthContext,
    *,
    location_id: uuid.UUID,
    name: str,
    default_selling_price: object,
    initial_quantity: object,
    reorder_level: object,
    mrp: object | None = None,
    unit_code: str | None = None,
) -> ShelfItemCreated:
    """Create a product in Stock with opening stock and place it on the open shelf."""
    ctx.require(Permission.CATALOG_WRITE)
    ctx.require(Permission.INVENTORY_ADJUST)
    branch_id = ctx.requires_branch

    locations = LocationService(session)
    shelf = locations.require_shelf(ctx, location_id)

    clean_name = name.strip()
    if not clean_name:
        raise ValidationFailed({"name": "Enter the item name."})

    price = assert_not_negative(
        assert_scale_within(
            parse_decimal(default_selling_price, field_name="default_selling_price"),
            max_places=4,
            field_name="default_selling_price",
        ),
        field_name="default_selling_price",
    )
    parsed_mrp = (
        assert_not_negative(
            assert_scale_within(
                parse_decimal(mrp, field_name="mrp"),
                max_places=4,
                field_name="mrp",
            ),
            field_name="mrp",
        )
        if mrp is not None and str(mrp).strip() != ""
        else None
    )
    opening_qty = _parse_whole_non_negative(
        initial_quantity,
        field_name="initial_quantity",
        empty_message="Enter the initial stock quantity.",
    )
    min_qty = _parse_whole_non_negative(
        reorder_level,
        field_name="reorder_level",
        empty_message="Enter the minimum stock quantity.",
    )

    catalog = CatalogService(session)
    existing = catalog.find_by_exact_name(ctx, clean_name)
    if existing:
        active = [row for row in existing if row[2]]
        if active:
            raise ValidationFailed(
                {
                    "name": (
                        f"An item called {active[0][1]!r} already exists in Stock. "
                        "Search for it above to put it on this shelf."
                    )
                }
            )
        raise ProductInactive(
            f"{existing[0][1]!r} was deleted from Stock. Restore it from Deleted items "
            "instead of creating a duplicate."
        )

    units = catalog.ensure_default_units(ctx)
    requested_unit = (unit_code or DEFAULT_UNIT_CODE).strip() or DEFAULT_UNIT_CODE
    chosen = next(
        (u for u in units if u.code.upper() == requested_unit.upper()),
        None,
    )
    if chosen is None:
        raise ValidationFailed({"unit_code": f"`{requested_unit}` is not a known unit."})

    product = catalog.create_product(
        ctx,
        name=clean_name,
        unit_code=chosen.code,
        default_selling_price=price,
        mrp=parsed_mrp,
        reorder_level=min_qty,
    )

    inventory = InventoryService(session)
    if opening_qty > ZERO:
        inventory.apply_movements(
            ctx,
            branch_id=branch_id,
            movements=[
                MovementRequest(
                    product_id=product.id,
                    quantity=opening_qty,
                    reason=MovementReason.OPENING,
                    source_type="shelf_create",
                    source_id=product.id,
                )
            ],
        )
        audit.record_for(
            session,
            ctx,
            action=AuditAction.INVENTORY_ADJUSTED,
            entity_type="inventory_balance",
            entity_id=product.id,
            after={
                "product_id": str(product.id),
                "branch_id": str(branch_id),
                "reason": MovementReason.OPENING.value,
                "quantity": format(opening_qty, "f"),
                "source": "shelf_create",
                "location_id": str(shelf.id),
            },
        )
        stock_quantity = opening_qty
    else:
        stock_quantity = inventory.ensure_zero_balance(
            ctx, branch_id=branch_id, product_id=product.id
        )

    # Place without raising `stock_placement` (this is a deliberate shelf creation,
    # never a counter-side unregistered billing item).
    locations.place(ctx, product_id=product.id, location_id=shelf.id)

    paths = locations.placements_for_product(ctx, product.id)
    code = next((p.code for p in paths if p.shelf_id == shelf.id), "")

    return ShelfItemCreated(
        product_id=product.id,
        name=product.name,
        sku=product.sku,
        unit_code=product.unit_code,
        default_selling_price=product.default_selling_price,
        mrp=product.mrp,
        stock_quantity=stock_quantity if stock_quantity is not None else ZERO,
        reorder_level=product.reorder_level,
        location_id=shelf.id,
        code=code,
    )
