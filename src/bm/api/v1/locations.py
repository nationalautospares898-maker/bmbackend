"""Storage locations — the godam → rack → shelf tree (owner request, 2026-12-17).

The Stock area's second view: the shop as it physically is, rather than as one list.
Godams hold racks, racks hold a grid of shelves, shelves hold parts. Each level can be
added or removed and each can carry a note, because `Godam 2` does not tell the owner
which building that was.

A **rack is a row of its godam** (`Rack 1`, `Rack 2`, `Rack 3`) and a
**shelf is one cell of that rack's grid**, which is why a shelf, alone among the three,
carries `row_no` and `column_no`. Parts are kept on shelves: the finest address the owner
asked to be able to give.

⚠️ **Nothing here moves stock.** A placement records *where a part is kept*, never *how
many are on that shelf* — the owner's explicit choice over per-shelf inventory — so
`inventory_balances` and `stock_movements` are untouched by every endpoint in this file
and invariant 4 is not in play. `stock_quantity` on a shelf listing is the product's
whole ledger figure, the same number the Stock list shows.

Permission is `catalog.read` for every read and `catalog.write` for every write —
reused rather than invented (`CLAUDE.md §8`), and resolving to exactly the people who
should rearrange a godam: owner, manager and stock keeper. `domain/locations/service.py`
carries the full reasoning.

No endpoint here takes an `Idempotency-Key`: none of them moves money or stock, so
invariant 9 does not apply. `POST /locations/{id}/items` is idempotent anyway — placing
a part that is already on the shelf is the same single fact, not a conflict.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Query, status
from pydantic import Field

from bm.api.deps import (
    CurrentContext,
    IdempotencyKey,
    ReadSession,
    SettingsDep,
    WriteSession,
    require,
)
from bm.api.v1.schemas.common import MoneyStr, QuantityStr, StrictModel
from bm.api.v1.schemas.responses import (
    LocationListOut,
    LocationOut,
    PlacedProductListOut,
    PlacementPathListOut,
    ProductLocationsOut,
    ShelfItemCreatedOut,
)
from bm.domain.auth.permissions import Permission
from bm.domain.catalog.images import ProductImageService, ProductImageSummary
from bm.domain.locations.create_item import create_product_on_shelf
from bm.domain.locations.service import (
    MAX_GRID_COORDINATE,
    MAX_NAME_LENGTH,
    MAX_NOTE_LENGTH,
    MAX_SHELF_ITEMS,
    LocationService,
    LocationView,
    PlacedProduct,
)
from bm.domain.shared.errors import ValidationFailed
from bm.domain.sync.idempotency import IdempotencyService

router = APIRouter(prefix="/locations", tags=["locations"])


class LocationCreateRequest(StrictModel):
    #: `godam`, `rack` or `shelf`. Validated against the closed set in the service,
    #: which also owns the rule about which kind may go inside which.
    kind: str = Field(min_length=1, max_length=8)
    #: `null` for a godam. Required for a rack or a shelf.
    parent_id: uuid.UUID | None = None
    #: **Optional, and normally omitted.** The owner presses `+` and the server names it
    #: `Godam 3` / `Rack 2` / `R2S4`; supplying a name is the rename-on-creation
    #: shortcut, not the usual path.
    name: str | None = Field(default=None, max_length=MAX_NAME_LENGTH)
    note: str | None = Field(default=None, max_length=MAX_NOTE_LENGTH)
    #: **A shelf's cell, and meaningless for anything else** — sending either for a godam
    #: or a rack is `422`. Omit both, as the application does, and the shelf goes below
    #: the rack's last one; send both to put it in an exact square.
    row_no: int | None = Field(default=None, ge=1, le=MAX_GRID_COORDINATE)
    column_no: int | None = Field(default=None, ge=1, le=MAX_GRID_COORDINATE)


class LocationRenameRequest(StrictModel):
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)


class LocationMoveRequest(StrictModel):
    """Where in its rack's grid a shelf should sit. Both required — half a coordinate
    is not a position."""

    row_no: int = Field(ge=1, le=MAX_GRID_COORDINATE)
    column_no: int = Field(ge=1, le=MAX_GRID_COORDINATE)


class LocationNoteRequest(StrictModel):
    #: `null` or an empty string clears the note. Stored as `NULL` either way, so "no
    #: note" is one state rather than two.
    note: str | None = Field(default=None, max_length=MAX_NOTE_LENGTH)


class PlacementRequest(StrictModel):
    product_id: uuid.UUID


class ShelfCreateItemRequest(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    default_selling_price: MoneyStr
    mrp: MoneyStr | None = None
    initial_quantity: QuantityStr
    reorder_level: QuantityStr
    unit_code: str | None = Field(default=None, max_length=16)


def _location_dict(view: LocationView) -> dict[str, Any]:
    return {
        "id": str(view.id),
        "kind": view.kind,
        "parent_id": str(view.parent_id) if view.parent_id else None,
        "name": view.name,
        "sequence_no": view.sequence_no,
        "row_no": view.row_no,
        "column_no": view.column_no,
        "note": view.note,
        "child_count": view.child_count,
        "item_count": view.item_count,
    }


def _product_dict(row: PlacedProduct, summary: ProductImageSummary | None = None) -> dict[str, Any]:
    return {
        "product_id": str(row.product_id),
        "name": row.name,
        "sku": row.sku,
        # Quantities cross the wire as strings (ADR-013) — a JSON number would be read
        # as an IEEE-754 double by the client.
        "stock_quantity": format(row.stock_quantity, "f"),
        "reorder_level": (
            format(row.reorder_level, "f") if row.reorder_level is not None else None
        ),
        "placement_count": row.placement_count,
        "mrp": format(row.mrp, "f") if row.mrp is not None else None,
        "image_count": summary.image_count if summary else 0,
        "primary_image_url": summary.primary_image_url if summary else None,
    }


def _product_list_response(
    rows: list[PlacedProduct],
    *,
    session: ReadSession,
    settings: SettingsDep,
    ctx: CurrentContext,
    limit: int,
) -> dict[str, Any]:
    summaries = ProductImageService(session, settings).summaries_for_products(
        ctx, [row.product_id for row in rows]
    )
    return {
        "items": [_product_dict(row, summaries.get(row.product_id)) for row in rows],
        "page": {"next_cursor": None, "has_more": False, "limit": limit},
    }


# --- the two questions asked from outside the tree ----------------------------


@router.get("/unplaced", responses={200: {"model": PlacedProductListOut}})
def list_unplaced_products(
    session: ReadSession,
    settings: SettingsDep,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
    limit: Annotated[int, Query(ge=1, le=MAX_SHELF_ITEMS)] = MAX_SHELF_ITEMS,
) -> dict[str, Any]:
    """Stocked parts not yet on any shelf.

    Its own bucket in the location view. Without it the tree would silently omit most of
    the catalogue the day the first godam is created, and a screen that hides what it
    does not know about is how parts get lost.
    """
    rows = LocationService(session).unplaced_products(ctx, limit=limit)
    return _product_list_response(rows, session=session, settings=settings, ctx=ctx, limit=limit)


@router.get("/awaiting-placement", responses={200: {"model": PlacedProductListOut}})
def list_products_awaiting_placement(
    session: ReadSession,
    settings: SettingsDep,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
    limit: Annotated[int, Query(ge=1, le=MAX_SHELF_ITEMS)] = MAX_SHELF_ITEMS,
) -> dict[str, Any]:
    """Parts typed onto a bill at the counter that still have no address.

    Deliberately narrower than `/unplaced`: that one is every stocked part not on a
    shelf — the whole catalogue, the day the first godam is created — while this one is
    the handful a cashier created mid-bill, which is the list the owner asked the Stock
    area to surface.

    Driven by the open `stock_placement` notifications, so this screen and the bell
    cannot disagree. Dismissing the bell does not empty this list: dismissing is not
    resolving, and an unplaced part is still unfindable. Placing the part is what clears
    it, from both.
    """
    rows = LocationService(session).awaiting_placement(ctx, limit=limit)
    return _product_list_response(rows, session=session, settings=settings, ctx=ctx, limit=limit)


@router.get("/for-product", responses={200: {"model": PlacementPathListOut}})
def list_placements_for_product(
    session: ReadSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
    product_id: Annotated[uuid.UUID, Query()],
) -> dict[str, Any]:
    """Where one part is kept — every shelf, each with its full path.

    Answered from the Stock list, where "where do I find this" is the question the
    location tree exists for. More than one path is normal: the same part really does
    sit in two godams, and with no quantity split between them nothing has to agree.
    """
    paths = LocationService(session).placements_for_product(ctx, product_id)
    return {
        "items": [
            {
                "shelf_id": str(path.shelf_id),
                "shelf_name": path.shelf_name,
                "row_no": path.row_no,
                "column_no": path.column_no,
                "rack_id": str(path.rack_id),
                "rack_name": path.rack_name,
                "godam_id": str(path.godam_id),
                "godam_name": path.godam_name,
                "code": path.code,
            }
            for path in paths
        ]
    }


@router.get("/for-products", responses={200: {"model": ProductLocationsOut}})
def list_placements_for_products(
    session: ReadSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
    product_ids: Annotated[str, Query(min_length=1)],
) -> dict[str, Any]:
    """Batch placement lookup for Billing: comma-separated UUIDs in one query."""
    parsed_ids: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw in product_ids.split(","):
        token = raw.strip()
        if not token:
            continue
        try:
            parsed = uuid.UUID(token)
        except ValueError as exc:
            raise ValidationFailed({"product_ids": f"Invalid UUID: {token}"}) from exc
        if parsed not in seen:
            seen.add(parsed)
            parsed_ids.append(parsed)
    if not parsed_ids:
        raise ValidationFailed({"product_ids": "Provide at least one product id."})
    if len(parsed_ids) > MAX_SHELF_ITEMS:
        raise ValidationFailed(
            {"product_ids": f"Request at most {MAX_SHELF_ITEMS} products at a time."}
        )

    grouped = LocationService(session).placements_for_products(ctx, parsed_ids)
    return {
        "items": [
            {
                "product_id": str(product_id),
                "locations": [
                    {
                        "code": loc.code,
                        "shelf_id": str(loc.shelf_id),
                        "shelf_name": loc.shelf_name,
                        "rack_id": str(loc.rack_id),
                        "rack_name": loc.rack_name,
                        "godam_id": str(loc.godam_id),
                        "godam_name": loc.godam_name,
                        "godam_sequence_no": loc.godam_sequence_no,
                        "rack_sequence_no": loc.rack_sequence_no,
                        "shelf_sequence_no": loc.shelf_sequence_no,
                    }
                    for loc in grouped[product_id]
                ],
            }
            for product_id in parsed_ids
            if product_id in grouped
        ]
    }


# --- the tree -----------------------------------------------------------------


@router.get("", responses={200: {"model": LocationListOut}})
def list_locations(
    session: ReadSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
) -> dict[str, Any]:
    """Every godam, rack and shelf, parents first.

    One request for the whole tree rather than one per level: the screen opens showing
    every godam with its counts, and drilling into a godam, then a rack, then a shelf is
    then local navigation over data already in hand. A request per level would make
    opening a godam feel slower than walking to it.
    """
    views = LocationService(session).tree(ctx)
    return {"items": [_location_dict(view) for view in views]}


@router.post("", status_code=status.HTTP_201_CREATED, responses={201: {"model": LocationOut}})
def create_location(
    body: LocationCreateRequest,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> dict[str, Any]:
    """Add a godam, a rack in a godam, or a shelf on a rack.

    `201` and the created row, so the client can show the new place — with the name and
    the cell the *server* chose — without re-reading the tree.
    """
    view = LocationService(session).create(
        ctx,
        kind=body.kind,
        parent_id=body.parent_id,
        name=body.name,
        note=body.note,
        row_no=body.row_no,
        column_no=body.column_no,
    )
    return _location_dict(view)


@router.patch("/{location_id}", responses={200: {"model": LocationOut}})
def rename_location(
    location_id: uuid.UUID,
    body: LocationRenameRequest,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> dict[str, Any]:
    """Call it what the shop calls it — `Godam 2` becomes `Main store`.

    Renaming never changes `sequence_no` or a shelf's cell, so the *next* godam is still
    `Godam 3`.
    """
    view = LocationService(session).rename(ctx, location_id, name=body.name)
    return _location_dict(view)


@router.put("/{location_id}/position", responses={200: {"model": LocationOut}})
def move_shelf(
    location_id: uuid.UUID,
    body: LocationMoveRequest,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> dict[str, Any]:
    """Put a shelf in a different square of the same rack.

    A change of **address only** — the parts on the shelf, their stock and their history
    are untouched, which is why rearranging a rack does not mean emptying it first.
    `422` for a godam or a rack (neither occupies a cell) and `422` when the target
    square is taken; the shelf stays on its own rack, because moving it to another one
    would silently relocate every part on it.
    """
    view = LocationService(session).move_shelf(
        ctx, location_id, row_no=body.row_no, column_no=body.column_no
    )
    return _location_dict(view)


@router.put("/{location_id}/note", responses={200: {"model": LocationOut}})
def set_location_note(
    location_id: uuid.UUID,
    body: LocationNoteRequest,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> dict[str, Any]:
    """The owner's reminder of which place this is.

    `PUT` rather than `PATCH`: the body replaces the note outright, and sending `null`
    is how it is cleared — which a `PATCH` would be entitled to read as "leave it
    alone".
    """
    view = LocationService(session).set_note(ctx, location_id, note=body.note)
    return _location_dict(view)


@router.delete("/{location_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_location(
    location_id: uuid.UUID,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> None:
    """Remove an empty godam, rack or shelf.

    `409 LOCATION_NOT_EMPTY` while anything is still inside, with `child_count` and
    `item_count` in `details` so the screen can say what — "still has 2 racks in it"
    is actionable where "cannot delete" is not.
    """
    LocationService(session).delete(ctx, location_id)


# --- what is kept where -------------------------------------------------------


@router.get("/{location_id}/items", responses={200: {"model": PlacedProductListOut}})
def list_shelf_items(
    location_id: uuid.UUID,
    session: ReadSession,
    settings: SettingsDep,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
    limit: Annotated[int, Query(ge=1, le=MAX_SHELF_ITEMS)] = MAX_SHELF_ITEMS,
) -> dict[str, Any]:
    """The parts on one shelf.

    Only a shelf holds parts; asking a godam or a rack gives `422`, not an empty list,
    because an empty list would read as "this godam is empty" when it is simply the
    wrong question.

    `stock_quantity` is each part's **whole** stock figure, not a per-shelf count.
    Filtering is the client's: the list is capped at 200 and a counter PC filters 200
    rows faster than it can ask the server to.
    """
    rows = LocationService(session).shelf_contents(ctx, location_id, limit=limit)
    return _product_list_response(rows, session=session, settings=settings, ctx=ctx, limit=limit)


@router.post(
    "/{location_id}/items",
    status_code=status.HTTP_204_NO_CONTENT,
)
def place_product(
    location_id: uuid.UUID,
    body: PlacementRequest,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> None:
    """Record that a part is kept on this shelf.

    Idempotent: placing a part that is already here succeeds and changes nothing, so a
    double-click is not an error for whoever clicked second. Moving a part between
    shelves is this call plus a `DELETE` on the old one — never an update, so a
    half-finished move leaves the part findable in both places rather than in neither.
    """
    LocationService(session).place(ctx, product_id=body.product_id, location_id=location_id)


@router.post(
    "/{location_id}/items:create",
    status_code=status.HTTP_201_CREATED,
    responses={201: {"model": ShelfItemCreatedOut}},
)
def create_item_on_shelf(
    location_id: uuid.UUID,
    body: ShelfCreateItemRequest,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
    idempotency_key: IdempotencyKey,
) -> dict[str, Any]:
    """Create a canonical product with initial stock and place it on this shelf."""
    idempotency = IdempotencyService(session)
    claim = idempotency.claim(
        business_id=ctx.business_id,
        endpoint="POST /locations/{location_id}/items:create",
        key=idempotency_key,
        body={"location_id": str(location_id), **body.model_dump(mode="json")},
        user_id=ctx.user_id,
        device_id=ctx.device_id,
    )
    if claim.replayed:
        return cast("dict[str, Any]", claim.stored_body)

    created = create_product_on_shelf(
        session,
        ctx,
        location_id=location_id,
        name=body.name,
        default_selling_price=body.default_selling_price,
        mrp=body.mrp,
        initial_quantity=body.initial_quantity,
        reorder_level=body.reorder_level,
        unit_code=body.unit_code,
    )
    payload: dict[str, Any] = {
        "product_id": str(created.product_id),
        "name": created.name,
        "sku": created.sku,
        "unit_code": created.unit_code,
        "default_selling_price": format(created.default_selling_price, "f"),
        "mrp": format(created.mrp, "f") if created.mrp is not None else None,
        "stock_quantity": format(created.stock_quantity, "f"),
        "reorder_level": (
            format(created.reorder_level, "f") if created.reorder_level is not None else None
        ),
        "location_id": str(created.location_id),
        "code": created.code,
    }
    idempotency.store_response(claim, status_code=201, body=payload)
    return payload


@router.delete(
    "/{location_id}/items/{product_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def unplace_product(
    location_id: uuid.UUID,
    product_id: uuid.UUID,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
) -> None:
    """Take a part off this shelf. The part, its stock and its history are untouched."""
    LocationService(session).unplace(ctx, product_id=product_id, location_id=location_id)
