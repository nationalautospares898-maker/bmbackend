"""Deleting a stock item, and bringing it back within ten days (owner request, 2026-12-24).

What has to hold: a deleted part is gone from every list a person works from, nothing
about it is lost, and restoring puts back exactly what was there — count, shelf and all.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from bm.domain.auth.permissions import SystemRole
from tests.fixtures import Tenant, create_tenant, create_user

pytestmark = pytest.mark.db

API = "/api/v1"


def _login(
    client: TestClient, session: Session, tenant: Tenant, username: str, role: SystemRole
) -> dict[str, str]:
    user = create_user(session, tenant, username=username, role=role, all_branches=True)
    token = client.post(
        f"{API}/auth/login",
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
    owner = _login(api_client, migration_session, tenant, "delowner", SystemRole.OWNER)
    assert api_client.post(f"{API}/units:ensure-defaults", headers=owner).status_code == 200
    return owner


def _keyed(headers: dict[str, str]) -> dict[str, str]:
    return {**headers, "Idempotency-Key": str(uuid.uuid4())}


def _receive(
    client: TestClient, headers: dict[str, str], name: str, stock: str = "20", min_qty: str = "5"
) -> Any:
    return client.post(
        f"{API}/inventory/stock-entries",
        headers=_keyed(headers),
        json={"entries": [{"item": name, "price": "450", "min_qty": min_qty, "stock_qty": stock}]},
    )


def _stocked(client: TestClient, headers: dict[str, str], name: str, **kwargs: str) -> str:
    response = _receive(client, headers, name, **kwargs)
    assert response.status_code < 300, response.text
    return str(response.json()["items"][0]["product_id"])


def _delete(client: TestClient, headers: dict[str, str], product_id: str) -> None:
    response = client.post(f"{API}/products/{product_id}:deactivate", headers=headers)
    assert response.status_code == 204, response.text


def _restore(client: TestClient, headers: dict[str, str], product_id: str) -> Any:
    return client.post(f"{API}/products/{product_id}:restore", headers=headers)


def _deleted(client: TestClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    response = client.get(f"{API}/products/deleted", headers=headers)
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


def _stock_list(client: TestClient, headers: dict[str, str]) -> dict[str, str]:
    items = client.get(f"{API}/inventory/balances", headers=headers).json()["items"]
    return {item["product_id"]: item["quantity"] for item in items}


def _age(session: Session, product_id: str, age: str) -> None:
    """Pretend it was deleted `age` ago."""
    session.execute(
        text("UPDATE products SET deleted_at = now() - CAST(:age AS interval) WHERE id = :id"),
        {"age": age, "id": product_id},
    )
    session.commit()


def _bell(client: TestClient, headers: dict[str, str], product_id: str) -> list[str]:
    items = client.get(f"{API}/notifications", headers=headers).json()["notifications"]
    return [item["kind"] for item in items if item["entity_id"] == product_id]


def test_deleting_moves_an_item_from_stock_to_the_deleted_list(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    gone = _stocked(api_client, headers, "Brake shoe")
    kept = _stocked(api_client, headers, "Clutch plate")

    _delete(api_client, headers, gone)

    assert set(_stock_list(api_client, headers)) == {kept}
    [item] = _deleted(api_client, headers)
    assert item["product_id"] == gone
    assert item["name"] == "Brake shoe"
    assert item["quantity"] == "20.000"
    assert item["days_left"] == 10
    found = api_client.get(f"{API}/products/search", headers=headers, params={"query": "brake"})
    assert found.json()["items"] == []


def test_restoring_brings_back_the_same_count_and_no_new_movement(
    api_client: TestClient, migration_session: Session, headers: dict[str, str]
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    _delete(api_client, headers, product_id)

    assert _restore(api_client, headers, product_id).status_code == 204

    assert _stock_list(api_client, headers) == {product_id: "20.000"}
    assert _deleted(api_client, headers) == []
    movements = migration_session.execute(
        text("SELECT count(*) FROM stock_movements WHERE product_id = :id"), {"id": product_id}
    ).scalar_one()
    assert movements == 1


def test_both_actions_are_audited_once_however_often_they_are_pressed(
    api_client: TestClient, migration_session: Session, headers: dict[str, str]
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    _delete(api_client, headers, product_id)
    _delete(api_client, headers, product_id)
    assert _restore(api_client, headers, product_id).status_code == 204
    assert _restore(api_client, headers, product_id).status_code == 204

    actions = (
        migration_session.execute(
            text(
                "SELECT action FROM audit_logs WHERE entity_id = :id"
                " AND action IN ('product.deactivated', 'product.restored') ORDER BY created_at"
            ),
            {"id": product_id},
        )
        .scalars()
        .all()
    )
    assert actions == ["product.deactivated", "product.restored"]


def test_deleting_again_does_not_restart_the_ten_days(
    api_client: TestClient, migration_session: Session, headers: dict[str, str]
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    _delete(api_client, headers, product_id)
    _age(migration_session, product_id, "9 days 1 hour")

    _delete(api_client, headers, product_id)

    [item] = _deleted(api_client, headers)
    assert item["days_left"] == 1
    assert _restore(api_client, headers, product_id).status_code == 204


def test_after_ten_days_it_is_not_listed_and_cannot_be_restored(
    api_client: TestClient, migration_session: Session, headers: dict[str, str]
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    _delete(api_client, headers, product_id)
    _age(migration_session, product_id, "10 days 1 minute")

    assert _deleted(api_client, headers) == []
    assert _restore(api_client, headers, product_id).status_code == 422
    assert _stock_list(api_client, headers) == {}


def test_the_name_is_held_while_it_can_be_restored_and_free_afterwards(
    api_client: TestClient, migration_session: Session, headers: dict[str, str]
) -> None:
    old = _stocked(api_client, headers, "Brake shoe")
    _delete(api_client, headers, old)

    for refused in (
        _receive(api_client, headers, "brake shoe"),
        api_client.post(f"{API}/inventory/new-items", headers=headers, json={"name": "Brake Shoe"}),
    ):
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "PRODUCT_INACTIVE"

    _age(migration_session, old, "11 days")
    new = _stocked(api_client, headers, "Brake shoe", stock="7")
    assert new != old
    assert _stock_list(api_client, headers) == {new: "7.000"}


def test_a_bill_holding_a_deleted_item_is_refused_by_name(
    api_client: TestClient, headers: dict[str, str], tenant: Tenant
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    _delete(api_client, headers, product_id)

    response = api_client.post(
        f"{API}/sales:finalize",
        headers=_keyed(headers),
        json={
            "counter_id": str(tenant.counter_id),
            "sale_type": "cash",
            "lines": [
                {
                    "product_id": product_id,
                    "quantity": "1.000",
                    "unit_price": "450.0000",
                    "price_source": "catalog",
                }
            ],
            "payment": {"method": "cash", "amount": "450.00"},
        },
    )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "PRODUCT_INACTIVE"
    assert error["details"]["lines"] == [{"product_id": product_id, "name": "Brake shoe"}]


def test_its_shelf_is_remembered_but_does_not_show_it(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    shelf = _shelf(api_client, headers)
    placed = api_client.post(
        f"{API}/locations/{shelf}/items", headers=headers, json={"product_id": product_id}
    )
    assert placed.status_code < 300, placed.text

    _delete(api_client, headers, product_id)
    assert _on_shelf(api_client, headers, shelf) == ([], 0)

    _restore(api_client, headers, product_id)
    assert _on_shelf(api_client, headers, shelf) == ([product_id], 1)


def test_a_shelf_holding_only_deleted_items_can_be_removed(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    shelf = _shelf(api_client, headers)
    api_client.post(
        f"{API}/locations/{shelf}/items", headers=headers, json={"product_id": product_id}
    )
    _delete(api_client, headers, product_id)

    removed = api_client.delete(f"{API}/locations/{shelf}", headers=headers)
    assert removed.status_code < 300, removed.text

    assert _restore(api_client, headers, product_id).status_code == 204
    assert _stock_list(api_client, headers) == {product_id: "20.000"}


def test_the_bell_is_quiet_about_a_deleted_item_until_it_returns(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    low = _stocked(api_client, headers, "Brake shoe", stock="2", min_qty="5")
    created = api_client.post(
        f"{API}/inventory/new-items", headers=headers, json={"name": "Gear lever"}
    ).json()["product"]["id"]
    assert _bell(api_client, headers, low) == ["low_stock"]
    assert _bell(api_client, headers, created) == ["stock_placement"]

    _delete(api_client, headers, low)
    _delete(api_client, headers, created)
    assert _bell(api_client, headers, low) == []
    assert _bell(api_client, headers, created) == []

    _restore(api_client, headers, low)
    _restore(api_client, headers, created)
    assert _bell(api_client, headers, low) == ["low_stock"]
    assert _bell(api_client, headers, created) == ["stock_placement"]


def test_a_new_item_from_billing_returns_to_the_new_items_list(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    def waiting() -> list[str]:
        items = api_client.get(f"{API}/inventory/new-items", headers=headers).json()["items"]
        return [item["product_id"] for item in items]

    product_id = api_client.post(
        f"{API}/inventory/new-items", headers=headers, json={"name": "Gear lever"}
    ).json()["product"]["id"]
    _delete(api_client, headers, product_id)
    assert waiting() == []
    added = api_client.post(
        f"{API}/inventory/new-items/{product_id}:add-to-stock",
        headers=_keyed(headers),
        json={"price": "475", "min_qty": "10", "stock_qty": "20"},
    )
    assert added.json()["error"]["code"] == "PRODUCT_INACTIVE"

    _restore(api_client, headers, product_id)
    assert waiting() == [product_id]


def test_a_cashier_can_neither_delete_nor_restore_nor_see_the_list(
    api_client: TestClient, migration_session: Session, headers: dict[str, str], tenant: Tenant
) -> None:
    product_id = _stocked(api_client, headers, "Brake shoe")
    cashier = _login(api_client, migration_session, tenant, "delcashier", SystemRole.CASHIER)

    url = f"{API}/products/{product_id}"
    assert api_client.post(f"{url}:deactivate", headers=cashier).status_code == 403
    assert api_client.post(f"{url}:restore", headers=cashier).status_code == 403
    assert api_client.get(f"{API}/products/deleted", headers=cashier).status_code == 403
    assert _stock_list(api_client, headers) == {product_id: "20.000"}


def test_another_shops_item_does_not_exist(
    api_client: TestClient,
    migration_session: Session,
    headers: dict[str, str],
    tenant: Tenant,
) -> None:
    second_tenant = create_tenant(
        migration_session, display_name="OTHER SHOP", branch_code="OTH", counter_code="X1"
    )
    product_id = _stocked(api_client, headers, "Brake shoe")
    _delete(api_client, headers, product_id)
    other = _login(api_client, migration_session, second_tenant, "delother", SystemRole.OWNER)

    assert _restore(api_client, other, product_id).status_code == 404
    assert _deleted(api_client, other) == []


# --- helpers ------------------------------------------------------------------


def _shelf(client: TestClient, headers: dict[str, str]) -> str:
    parent: str | None = None
    for kind in ("godam", "rack", "shelf"):
        response = client.post(
            f"{API}/locations", headers=headers, json={"kind": kind, "parent_id": parent}
        )
        assert response.status_code == 201, response.text
        parent = str(response.json()["id"])
    assert parent is not None
    return parent


def _on_shelf(client: TestClient, headers: dict[str, str], shelf: str) -> tuple[list[str], int]:
    items = client.get(f"{API}/locations/{shelf}/items", headers=headers).json()["items"]
    tree = client.get(f"{API}/locations", headers=headers).json()["items"]
    count = next(node["item_count"] for node in tree if node["id"] == shelf)
    return [item["product_id"] for item in items], count
