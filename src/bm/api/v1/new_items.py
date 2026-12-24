"""Items created while billing (owner request, 2026-12-23).

The rules, and what "waiting" means, are in `domain/stockentry/new_items.py`. Under
`/inventory` because that is where the list is worked through; the two endpoints the bill
calls need only the permission that lets a cashier add a missing part at all.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, status
from pydantic import Field

from bm.api.deps import (
    CurrentContext,
    IdempotencyKey,
    ReadSession,
    WriteSession,
    require,
    require_any,
)
from bm.api.v1.catalog import product_dict, stock_as_of
from bm.api.v1.schemas.common import MoneyStr, QuantityStr, StrictModel
from bm.api.v1.schemas.responses import (
    NewItemAddedOut,
    NewItemOut,
    NewItemsOut,
    NewItemsPreparedOut,
)
from bm.domain.auth.permissions import Permission
from bm.domain.stockentry.new_items import NewItemService, SaleLine
from bm.domain.sync.idempotency import IdempotencyService

router = APIRouter(prefix="/inventory", tags=["inventory"])

MayCreate = Annotated[
    CurrentContext, Depends(require_any(Permission.CATALOG_CREATE, Permission.CATALOG_WRITE))
]


class NewItemRequest(StrictModel):
    """A name and nothing else — the owner asked for no questions at the counter."""

    name: str = Field(min_length=1, max_length=200)


class NewItemSaleLine(StrictModel):
    product_id: uuid.UUID
    quantity: QuantityStr
    unit_price: MoneyStr


class PrepareSaleRequest(StrictModel):
    lines: list[NewItemSaleLine] = Field(min_length=1, max_length=999)


class AddToStockRequest(StrictModel):
    price: MoneyStr
    min_qty: QuantityStr
    #: Added to whatever is on record. Never a new total.
    stock_qty: QuantityStr


@router.post(
    "/new-items", status_code=status.HTTP_201_CREATED, responses={201: {"model": NewItemOut}}
)
def create_new_item(body: NewItemRequest, session: WriteSession, ctx: MayCreate) -> dict[str, Any]:
    """Create a part from the bill being written. Idempotent on its name."""
    view, awaiting = NewItemService(session).create(ctx, name=body.name)
    return {
        "product": product_dict(
            view, as_of=stock_as_of(), may_see_cost=ctx.has(Permission.CATALOG_COST_READ)
        ),
        "awaiting_stock": awaiting,
    }


@router.get("/new-items", responses={200: {"model": NewItemsOut}})
def list_new_items(
    session: ReadSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_READ))],
) -> dict[str, Any]:
    """Created while billing and not added to stock yet, newest first."""
    return {
        "items": [
            {
                "product_id": str(item.product_id),
                "name": item.name,
                "selling_price": format(item.selling_price, "f"),
                "quantity_sold": format(item.quantity_sold, "f"),
                "quantity": format(item.quantity, "f"),
            }
            for item in NewItemService(session).waiting(ctx)
        ],
        "as_of": stock_as_of(),
    }


@router.post("/new-items:prepare-sale", responses={200: {"model": NewItemsPreparedOut}})
def prepare_sale(body: PrepareSaleRequest, session: WriteSession, ctx: MayCreate) -> dict[str, Any]:
    """Make the waiting items on a refused bill sellable, then let the client retry.

    Takes no `Idempotency-Key` because it converges by itself: it tops stock up *to* the
    quantity needed, so repeating it changes nothing. `prepared` is empty when no line was
    a waiting item, which tells the client not to retry.
    """
    prepared = NewItemService(session).prepare_for_sale(
        ctx,
        [
            SaleLine(product_id=line.product_id, quantity=line.quantity, unit_price=line.unit_price)
            for line in body.lines
        ],
    )
    return {"prepared": [str(product_id) for product_id in prepared]}


@router.post("/new-items/{product_id}:add-to-stock", responses={200: {"model": NewItemAddedOut}})
def add_new_item_to_stock(
    product_id: uuid.UUID,
    body: AddToStockRequest,
    session: WriteSession,
    ctx: Annotated[CurrentContext, Depends(require(Permission.CATALOG_WRITE))],
    idempotency_key: IdempotencyKey,
) -> dict[str, Any]:
    """Record the real count of one waiting item. `inventory.adjust` is also required,
    and is asserted by the service."""
    idempotency = IdempotencyService(session)
    claim = idempotency.claim(
        business_id=ctx.business_id,
        endpoint="POST /inventory/new-items:add-to-stock",
        key=idempotency_key,
        body={"product_id": str(product_id), **body.model_dump(mode="json")},
        user_id=ctx.user_id,
        device_id=ctx.device_id,
    )
    if claim.replayed:
        return cast("dict[str, Any]", claim.stored_body)

    added = NewItemService(session).add_to_stock(
        ctx, product_id, price=body.price, min_qty=body.min_qty, stock_qty=body.stock_qty
    )
    payload = {
        "product_id": str(added.product_id),
        "quantity_added": format(added.quantity_added, "f"),
        "quantity_after": format(added.quantity_after, "f"),
    }
    idempotency.store_response(claim, status_code=200, body=payload)
    return payload
