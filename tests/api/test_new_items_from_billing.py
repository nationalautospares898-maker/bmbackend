"""Items created while billing: on the bill at once, into stock later (2026-12-23).

The owner's flow, driven over HTTP: type an unknown part, sell it, find it afterwards in
a list of its own, and add it to stock one item at a time.

The tests that earn this file are the negative ones. Making a brand-new item printable
must not open a way to sell an **ordinary** part below its count, must not record the same
pieces twice, and must not give a cashier authority over stock they did not have.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from bm.domain.auth.permissions import SystemRole
from tests.fixtures import Tenant, create_user

pytestmark = pytest.mark.db

NEW_ITEMS = "/api/v1/inventory/new-items"


def _login(
    client: TestClient, session: Session, tenant: Tenant, username: str, role: SystemRole
) -> dict[str, str]:
    user = create_user(session, tenant, username=username, role=role, all_branches=True)
    token = client.post(
        "/api/v1/auth/login",
        json={
            "username": user.username,
            "password": user.password,
            "device": {"id": str(user.device_id), "label": "Counter PC"},
        },
    ).json()["access_token"]
    return {
        "Authorization": f"Bearer {token}",
        "X-Device-Id": str(user.device_id),
        "X-Counter-Id": str(tenant.counter_id),
    }


@pytest.fixture
def headers(api_client: TestClient, migration_session: Session, tenant: Tenant) -> dict[str, str]:
    owner = _login(api_client, migration_session, tenant, "newowner", SystemRole.OWNER)
    assert api_client.post("/api/v1/units:ensure-defaults", headers=owner).status_code == 200
    return owner


@pytest.fixture
def cashier(
    api_client: TestClient, migration_session: Session, tenant: Tenant, headers: dict[str, str]
) -> dict[str, str]:
    return _login(api_client, migration_session, tenant, "newcashier", SystemRole.CASHIER)


def _keyed(headers: dict[str, str], key: str | None = None) -> dict[str, str]:
    return {**headers, "Idempotency-Key": key or str(uuid.uuid4())}


def _create(client: TestClient, headers: dict[str, str], name: str = "Gear lever") -> str:
    response = client.post(NEW_ITEMS, headers=headers, json={"name": name})
    assert response.status_code == 201, response.text
    assert response.json()["awaiting_stock"] is True
    return str(response.json()["product"]["id"])


def _sell(
    client: TestClient,
    headers: dict[str, str],
    tenant: Tenant,
    product_id: str,
    *,
    quantity: int = 2,
    price: int = 450,
) -> Any:
    return client.post(
        "/api/v1/sales:finalize",
        headers=_keyed(headers),
        json={
            "counter_id": str(tenant.counter_id),
            "sale_type": "cash",
            "lines": [
                {
                    "product_id": product_id,
                    "quantity": f"{quantity}.000",
                    "unit_price": f"{price}.0000",
                    "price_source": "manual_override",
                }
            ],
            "payment": {"method": "cash", "amount": f"{quantity * price}.00"},
        },
    )


def _prepare(
    client: TestClient,
    headers: dict[str, str],
    product_id: str,
    *,
    quantity: int = 2,
    price: int = 450,
) -> list[str]:
    response = client.post(
        f"{NEW_ITEMS}:prepare-sale",
        headers=headers,
        json={
            "lines": [
                {
                    "product_id": product_id,
                    "quantity": f"{quantity}.000",
                    "unit_price": f"{price}.0000",
                }
            ]
        },
    )
    assert response.status_code == 200, response.text
    prepared: list[str] = response.json()["prepared"]
    return prepared


def _add(
    client: TestClient,
    headers: dict[str, str],
    product_id: str,
    *,
    stock: str = "20",
    key: str | None = None,
) -> Any:
    return client.post(
        f"{NEW_ITEMS}/{product_id}:add-to-stock",
        headers=_keyed(headers, key),
        json={"price": "475", "min_qty": "10", "stock_qty": stock},
    )


def _waiting(client: TestClient, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    response = client.get(NEW_ITEMS, headers=headers)
    assert response.status_code == 200, response.text
    return {row["product_id"]: row for row in response.json()["items"]}


def _quantity(client: TestClient, headers: dict[str, str], product_id: str) -> str:
    stock = client.get(f"/api/v1/products/{product_id}", headers=headers).json()["stock"]
    return str(stock["branch_quantity"]) if stock else "0.000"


def _needs_shelf(client: TestClient, headers: dict[str, str]) -> set[str]:
    rows = client.get("/api/v1/locations/awaiting-placement", headers=headers).json()["items"]
    return {row["product_id"] for row in rows}


# --- the owner's flow ---------------------------------------------------------


def test_a_new_item_is_sold_listed_and_then_added_to_stock(
    api_client: TestClient, headers: dict[str, str], tenant: Tenant
) -> None:
    product_id = _create(api_client, headers)

    # Listed at once, with nothing claimed about stock, price or sales.
    row = _waiting(api_client, headers)[product_id]
    assert (row["name"], row["quantity_sold"]) == ("Gear lever", "0")

    # The ordinary rule still refuses it; preparing is what makes it sellable.
    refused = _sell(api_client, headers, tenant, product_id)
    assert refused.json()["error"]["code"] == "INSUFFICIENT_STOCK"
    assert _prepare(api_client, headers, product_id) == [product_id]
    sold = _sell(api_client, headers, tenant, product_id)
    assert sold.status_code == 201, sold.text

    # Exactly the pieces sold were recorded: nothing is left over and nothing is negative.
    assert _quantity(api_client, headers, product_id) == "0.000"
    row = _waiting(api_client, headers)[product_id]
    assert row["quantity_sold"] == "2.000"
    assert row["selling_price"] == "450.0000"
    # One list at a time: it does not need a shelf until it has been counted.
    assert product_id not in _needs_shelf(api_client, headers)

    added = _add(api_client, headers, product_id)
    assert added.status_code == 200, added.text
    assert added.json()["quantity_after"] == "20.000"
    assert product_id not in _waiting(api_client, headers)
    assert product_id in _needs_shelf(api_client, headers)
    product = api_client.get(f"/api/v1/products/{product_id}", headers=headers).json()
    assert product["default_selling_price"] == "475.0000"


def test_the_sale_is_not_marked_as_an_oversell(
    api_client: TestClient, headers: dict[str, str], tenant: Tenant, migration_session: Session
) -> None:
    """Recording the pieces is the truth; an override would be a different statement."""
    product_id = _create(api_client, headers)
    _prepare(api_client, headers, product_id)
    assert _sell(api_client, headers, tenant, product_id).status_code == 201

    rows = migration_session.execute(
        text(
            "SELECT source_type, quantity_delta, oversell_override FROM stock_movements"
            " WHERE product_id = :p ORDER BY created_at, id"
        ),
        {"p": product_id},
    ).all()
    assert [(r[0], str(r[1]), r[2]) for r in rows] == [
        ("counter_sale", "2.000", False),
        ("invoice", "-2.000", False),
    ]


def test_a_new_item_can_be_sold_again_before_it_is_added_to_stock(
    api_client: TestClient, headers: dict[str, str], tenant: Tenant
) -> None:
    product_id = _create(api_client, headers)
    for _ in range(2):
        _prepare(api_client, headers, product_id)
        assert _sell(api_client, headers, tenant, product_id).status_code == 201
    assert _waiting(api_client, headers)[product_id]["quantity_sold"] == "4.000"


# --- what it must not do ------------------------------------------------------


def test_an_ordinary_part_that_is_short_is_not_topped_up(
    api_client: TestClient, headers: dict[str, str], tenant: Tenant
) -> None:
    """The no-overselling rule is untouched for every part that has been counted."""
    product_id = _create(api_client, headers)
    assert _add(api_client, headers, product_id, stock="1").status_code == 200

    assert _prepare(api_client, headers, product_id) == []
    assert _quantity(api_client, headers, product_id) == "1.000"
    refused = _sell(api_client, headers, tenant, product_id)
    assert refused.json()["error"]["code"] == "INSUFFICIENT_STOCK"


def test_preparing_twice_records_the_pieces_once(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    product_id = _create(api_client, headers)
    assert _prepare(api_client, headers, product_id) == [product_id]
    assert _prepare(api_client, headers, product_id) == []
    assert _quantity(api_client, headers, product_id) == "2.000"


def test_a_later_bill_cannot_change_the_price(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    product_id = _create(api_client, headers)
    _prepare(api_client, headers, product_id, price=450)
    _prepare(api_client, headers, product_id, price=1)
    assert _waiting(api_client, headers)[product_id]["selling_price"] == "450.0000"


def test_a_cashier_may_create_and_price_but_not_record_stock(
    api_client: TestClient, headers: dict[str, str], cashier: dict[str, str], tenant: Tenant
) -> None:
    """`inventory.adjust` still decides who may move stock."""
    product_id = _create(api_client, cashier)
    assert _prepare(api_client, cashier, product_id) == [product_id]
    assert _quantity(api_client, headers, product_id) == "0.000"
    refused = _sell(api_client, cashier, tenant, product_id)
    assert refused.json()["error"]["code"] == "INSUFFICIENT_STOCK"
    assert _add(api_client, cashier, product_id).status_code == 403


def test_adding_with_the_same_key_counts_once_and_a_second_add_is_refused(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    product_id = _create(api_client, headers)
    key = str(uuid.uuid4())
    first = _add(api_client, headers, product_id, key=key)
    assert _add(api_client, headers, product_id, key=key).json() == first.json()
    # Another counter, a moment later, from a list that has gone stale.
    assert _add(api_client, headers, product_id).status_code == 422
    assert _quantity(api_client, headers, product_id) == "20.000"


@pytest.mark.parametrize("stock", ["0", "-3", "2.5"])
def test_a_count_that_is_not_a_whole_positive_number_is_refused(
    api_client: TestClient, headers: dict[str, str], stock: str
) -> None:
    product_id = _create(api_client, headers)
    assert _add(api_client, headers, product_id, stock=stock).status_code == 422
    assert product_id in _waiting(api_client, headers)


def test_typing_the_same_name_again_does_not_make_a_twin(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    assert _create(api_client, headers, "Gear lever") == _create(
        api_client, headers, " gear  LEVER "
    )
    assert len(_waiting(api_client, headers)) == 1


def test_an_ordinary_product_with_that_name_is_returned_as_it_is(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    product_id = _create(api_client, headers)
    _add(api_client, headers, product_id)
    again = api_client.post(NEW_ITEMS, headers=headers, json={"name": "Gear lever"}).json()
    assert again["product"]["id"] == product_id
    assert again["awaiting_stock"] is False


def test_a_shelf_does_not_take_an_uncounted_item_off_the_list(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """A shelf answers "where", not "how many"."""
    product_id = _create(api_client, headers)
    parent: str | None = None
    for kind in ("godam", "rack", "shelf"):
        body = {"kind": kind, **({"parent_id": parent} if parent else {})}
        made = api_client.post("/api/v1/locations", headers=headers, json=body)
        assert made.status_code == 201, made.text
        parent = made.json()["id"]
    placed = api_client.post(
        f"/api/v1/locations/{parent}/items", headers=headers, json={"product_id": product_id}
    )
    assert placed.status_code == 204, placed.text
    assert product_id in _waiting(api_client, headers)

    # Counted afterwards, it already has its address and asks for nothing more.
    assert _add(api_client, headers, product_id).status_code == 200
    assert product_id not in _waiting(api_client, headers)
    assert product_id not in _needs_shelf(api_client, headers)


def test_another_shop_s_item_does_not_exist(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    assert _add(api_client, headers, str(uuid.uuid4())).status_code == 404
