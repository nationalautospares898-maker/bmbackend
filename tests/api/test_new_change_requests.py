"""Tests for the 6 local change requests:

1. Permanent removal (`:purge`) of canceled bills while keeping DB DELETE revoked.
2. Cancelling credit bills (unpaid, partially paid, fully paid, multi-bill customer).
3. Customer hard delete (no refs) vs blocked (refs/debt) vs archive & block new sales.
4. Product rename preserving identity/MRP/price/stock/placements/invoice snapshots
   and blocking duplicate active/recoverable names.
5. Atomic create-and-place product from an Inventory shelf (rollback, idempotency,
   authz, zero `New items` / `stock_placement` notification).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from bm.domain.auth.permissions import SystemRole
from tests.fixtures import Tenant, UserFixture, create_user

pytestmark = pytest.mark.db

D = Decimal


def _key() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid.uuid4())}


@pytest.fixture
def owner(migration_session: Session, tenant: Tenant) -> UserFixture:
    user = create_user(
        migration_session, tenant, username="owner-ncr", role=SystemRole.OWNER, all_branches=True
    )
    migration_session.commit()
    return user


@pytest.fixture
def headers(api_client: TestClient, owner: UserFixture, tenant: Tenant) -> dict[str, str]:
    token = api_client.post(
        "/api/v1/auth/login",
        json={
            "username": owner.username,
            "password": owner.password,
            "device": {"id": str(owner.device_id), "label": "Counter NCR PC"},
        },
    ).json()["access_token"]
    return {
        "Authorization": f"Bearer {token}",
        "X-Device-Id": str(owner.device_id),
        "X-Counter-Id": str(tenant.counter_id),
    }


@pytest.fixture
def cashier_headers(
    api_client: TestClient, migration_session: Session, tenant: Tenant
) -> dict[str, str]:
    user = create_user(
        migration_session,
        tenant,
        username="cashier-ncr",
        role=SystemRole.CASHIER,
        all_branches=True,
    )
    migration_session.commit()
    token = api_client.post(
        "/api/v1/auth/login",
        json={
            "username": user.username,
            "password": user.password,
            "device": {"id": str(user.device_id), "label": "Cashier NCR PC"},
        },
    ).json()["access_token"]
    return {
        "Authorization": f"Bearer {token}",
        "X-Device-Id": str(user.device_id),
        "X-Counter-Id": str(tenant.counter_id),
    }


def _create_stocked_item(
    api_client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    price: str = "500.00",
    mrp: str | None = "650.00",
    stock_qty: str = "20",
    min_qty: str = "5",
) -> str:
    row: dict[str, Any] = {
        "item": name,
        "price": price,
        "min_qty": min_qty,
        "stock_qty": stock_qty,
    }
    if mrp is not None:
        row["mrp"] = mrp
    resp = api_client.post(
        "/api/v1/inventory/stock-entries",
        headers={**headers, **_key()},
        json={"entries": [row]},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["items"][0]["product_id"])


def _finalize_sale(
    api_client: TestClient,
    headers: dict[str, str],
    tenant: Tenant,
    *,
    product_id: str,
    sale_type: str = "cash",
    qty: str = "2.000",
    unit_price: str = "500.0000",
    customer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    total = format((D(qty) * D(unit_price)).quantize(D("0.01")), "f")
    body: dict[str, Any] = {
        "counter_id": str(tenant.counter_id),
        "sale_type": sale_type,
        "lines": [
            {
                "product_id": product_id,
                "quantity": qty,
                "unit_price": unit_price,
                "price_source": "catalog",
            }
        ],
        "client_computed_total": total,
    }
    if sale_type == "cash":
        body["payment"] = {"method": "cash", "amount": total}
    if customer is not None:
        body["customer"] = customer
        if "name" in customer:
            body["header"] = {"customer_name": customer["name"]}
    resp = api_client.post(
        "/api/v1/sales:finalize",
        headers={**headers, **_key()},
        json=body,
    )
    assert resp.status_code in (200, 201), resp.text
    return dict(resp.json()["invoice"])


def _create_shelf(api_client: TestClient, headers: dict[str, str]) -> tuple[str, str, str]:
    g = api_client.post("/api/v1/locations", headers=headers, json={"kind": "godam"}).json()
    r = api_client.post(
        "/api/v1/locations",
        headers=headers,
        json={"kind": "rack", "parent_id": g["id"]},
    ).json()
    s = api_client.post(
        "/api/v1/locations",
        headers=headers,
        json={"kind": "shelf", "parent_id": r["id"]},
    ).json()
    return str(g["id"]), str(r["id"]), str(s["id"])


# --- 1. Permanent removal of canceled bills -----------------------------------


def test_cancel_and_purge_cash_bill_keeps_audit_and_blocks_active_purge(
    api_client: TestClient,
    headers: dict[str, str],
    cashier_headers: dict[str, str],
    tenant: Tenant,
    migration_session: Session,
    app_session: Session,
) -> None:
    product_id = _create_stocked_item(api_client, headers, name="Purge Cash Part", stock_qty="10")
    inv = _finalize_sale(api_client, headers, tenant, product_id=product_id, qty="3.000")
    inv_id = inv["id"]

    # Active bill cannot be purged.
    refused = api_client.post(f"/api/v1/invoices/{inv_id}:purge", headers={**headers, **_key()})
    assert refused.status_code == 409, refused.text

    # Cancel moves it to Canceled Bills and restores stock.
    cancel = api_client.post(
        f"/api/v1/invoices/{inv_id}:cancel",
        headers={**headers, **_key()},
        json={"reason": "wrong item billed at counter"},
    )
    assert cancel.status_code == 200, cancel.text

    # Cashier without billing.sale.cancel cannot purge.
    denied = api_client.post(
        f"/api/v1/invoices/{inv_id}:purge",
        headers={**cashier_headers, **_key()},
    )
    assert denied.status_code == 403, denied.text

    # Purge with idempotency key.
    purge_key = str(uuid.uuid4())
    purged = api_client.post(
        f"/api/v1/invoices/{inv_id}:purge",
        headers={**headers, "Idempotency-Key": purge_key},
    )
    assert purged.status_code == 200, purged.text
    assert purged.json()["status"] == "purged"

    # Replay returns identical response.
    replayed = api_client.post(
        f"/api/v1/invoices/{inv_id}:purge",
        headers={**headers, "Idempotency-Key": purge_key},
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["purged_at"] == purged.json()["purged_at"]

    # Second purge with a new key is safely idempotent.
    second = api_client.post(f"/api/v1/invoices/{inv_id}:purge", headers={**headers, **_key()})
    assert second.status_code == 200, second.text

    # Purged bill disappears from default list, cancelled list, and detail read.
    assert inv_id not in [
        r["id"] for r in api_client.get("/api/v1/invoices", headers=headers).json()["items"]
    ]
    assert inv_id not in [
        r["id"]
        for r in api_client.get(
            "/api/v1/invoices", headers=headers, params={"status": "cancelled"}
        ).json()["items"]
    ]
    assert api_client.get(f"/api/v1/invoices/{inv_id}", headers=headers).status_code == 404

    # Underlying audit/ledger row stays intact, invoice number is never reused.
    row = migration_session.execute(
        text("SELECT status, purged_at, invoice_number FROM invoices WHERE id = :id"),
        {"id": inv_id},
    ).one()
    assert row.status == "cancelled"
    assert row.purged_at is not None

    audit_count = migration_session.execute(
        text("SELECT count(*) FROM audit_logs WHERE entity_id = :id AND action = 'invoice.purged'"),
        {"id": inv_id},
    ).scalar_one()
    assert audit_count == 1

    # Physical DELETE remains forbidden to bm_app.
    with pytest.raises(ProgrammingError):
        app_session.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": inv_id})
    app_session.rollback()

    # Next sale gets a higher sequence number — never reuses the purged bill's number.
    inv2 = _finalize_sale(api_client, headers, tenant, product_id=product_id, qty="1.000")
    assert inv2["sequence_number"] > inv["sequence_number"]
    assert inv2["internal_reference"] != inv["internal_reference"]


# --- 2. Credit bill cancellation (unpaid / partial / full / multi-bill) -------


def test_cancel_credit_bills_unpaid_partial_full_and_multi_bill(
    api_client: TestClient,
    headers: dict[str, str],
    tenant: Tenant,
    migration_session: Session,
) -> None:
    product_id = _create_stocked_item(
        api_client, headers, name="Credit Cancel Part", stock_qty="20"
    )
    cust_id = str(uuid.uuid4())
    customer = {"mode": "new", "customer_id": cust_id, "name": "Suresh Traders"}

    # Bill 1: unpaid (1000)
    b1 = _finalize_sale(
        api_client,
        headers,
        tenant,
        product_id=product_id,
        sale_type="credit",
        qty="2.000",
        customer=customer,
    )
    existing = {"mode": "existing", "customer_id": cust_id}
    # Bill 2: partially paid (1000, paid 400)
    b2 = _finalize_sale(
        api_client,
        headers,
        tenant,
        product_id=product_id,
        sale_type="credit",
        qty="2.000",
        customer=existing,
    )
    pay2 = api_client.post(
        "/api/v1/payments",
        headers={**headers, **_key()},
        json={
            "customer_id": cust_id,
            "amount": "400.00",
            "method": "cash",
            "allocation": {
                "strategy": "invoice_specific",
                "allocations": [{"invoice_id": b2["id"], "amount": "400.00"}],
            },
        },
    )
    assert pay2.status_code == 200, pay2.text
    # Bill 3: stays active (500)
    _finalize_sale(
        api_client,
        headers,
        tenant,
        product_id=product_id,
        sale_type="credit",
        qty="1.000",
        customer=existing,
    )
    # Bill 4: fully paid (500)
    b4 = _finalize_sale(
        api_client,
        headers,
        tenant,
        product_id=product_id,
        sale_type="credit",
        qty="1.000",
        customer=existing,
    )
    pay4 = api_client.post(
        "/api/v1/payments",
        headers={**headers, **_key()},
        json={
            "customer_id": cust_id,
            "amount": "500.00",
            "method": "upi",
            "allocation": {
                "strategy": "invoice_specific",
                "allocations": [{"invoice_id": b4["id"], "amount": "500.00"}],
            },
        },
    )
    assert pay4.status_code == 200, pay4.text

    # Stock before cancellations: 20 - 6 = 14
    def _stock() -> Decimal:
        rows = api_client.get("/api/v1/inventory/balances", headers=headers).json()["items"]
        return D(next(r["quantity"] for r in rows if r["product_id"] == product_id))

    assert _stock() == D("14.000")

    # Cancel unpaid, partially paid, and fully paid bills.
    for bid in (b1["id"], b2["id"], b4["id"]):
        resp = api_client.post(
            f"/api/v1/invoices/{bid}:cancel",
            headers={**headers, **_key()},
            json={"reason": "customer returned goods and cancelled"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["credit_note_id"] is not None

    # Stock restored by 2 + 2 + 1 = 5 → 19
    assert _stock() == D("19.000")

    # Active Credit Bills customer summary shows ONLY b3 (500 outstanding).
    cc = api_client.get(
        "/api/v1/credit/customers", headers=headers, params={"include_settled": True}
    ).json()["items"]
    entry = next(r for r in cc if r["customer"]["id"] == cust_id)
    assert entry["invoice_count"] == 1
    assert D(entry["outstanding"]) == D("500.00")

    # Payments were NOT discarded.
    payments = api_client.get(
        "/api/v1/payments", headers=headers, params={"customer_id": cust_id}
    ).json()["items"]
    assert len(payments) == 2

    # Cancelled credit bills are visible in Canceled Bills and can be purged.
    cancelled_ids = {
        r["id"]
        for r in api_client.get(
            "/api/v1/invoices", headers=headers, params={"status": "cancelled"}
        ).json()["items"]
    }
    assert {b1["id"], b2["id"], b4["id"]} <= cancelled_ids

    purge_b1 = api_client.post(f"/api/v1/invoices/{b1['id']}:purge", headers={**headers, **_key()})
    assert purge_b1.status_code == 200, purge_b1.text
    assert b1["id"] not in {
        r["id"]
        for r in api_client.get(
            "/api/v1/invoices", headers=headers, params={"status": "cancelled"}
        ).json()["items"]
    }
    assert (
        migration_session.execute(
            text("SELECT count(*) FROM credit_notes WHERE original_invoice_id = :id"),
            {"id": b1["id"]},
        ).scalar_one()
        == 1
    )


def test_owner_cancels_old_and_edited_credit_bills_idempotently(
    api_client: TestClient,
    headers: dict[str, str],
    migration_session: Session,
    tenant: Tenant,
) -> None:
    """Owner may cancel old (> 24h) credit bills across every payment state, including
    previously edited/amended multi-product bills, restoring exact net stock once."""
    p_down = _create_stocked_item(api_client, headers, name="Edit Down Part", stock_qty="20")
    p_up = _create_stocked_item(api_client, headers, name="Edit Up Part", stock_qty="20")
    p_drop = _create_stocked_item(api_client, headers, name="Edit Drop Part", stock_qty="20")

    def _stock(pid: str) -> Decimal:
        rows = api_client.get("/api/v1/inventory/balances", headers=headers).json()["items"]
        return D(next(r["quantity"] for r in rows if r["product_id"] == pid))

    cust_id = str(uuid.uuid4())
    # Multi-product credit bill: down=5, up=1, drop=2 (total = 8 * 500 = 4000).
    sale = api_client.post(
        "/api/v1/sales:finalize",
        headers={**headers, **_key()},
        json={
            "counter_id": str(tenant.counter_id),
            "sale_type": "credit",
            "lines": [
                {
                    "product_id": p_down,
                    "quantity": "5.000",
                    "unit_price": "500.0000",
                    "price_source": "catalog",
                },
                {
                    "product_id": p_up,
                    "quantity": "1.000",
                    "unit_price": "500.0000",
                    "price_source": "catalog",
                },
                {
                    "product_id": p_drop,
                    "quantity": "2.000",
                    "unit_price": "500.0000",
                    "price_source": "catalog",
                },
            ],
            "customer": {"mode": "new", "customer_id": cust_id, "name": "Old Credit Motors"},
            "client_computed_total": "4000.00",
        },
    )
    assert sale.status_code == 201, sale.text
    inv = sale.json()["invoice"]
    inv_id = inv["id"]

    # Edit bill in place: down 5->2, up 1->3, drop removed (total = 5 * 500 = 2500).
    amend = api_client.post(
        f"/api/v1/invoices/{inv_id}:amend",
        headers={**headers, **_key()},
        json={
            "expected_version": 1,
            "reason": "adjusted quantities for customer",
            "lines": [
                {"product_id": p_down, "quantity": "2.000", "unit_price": "500.0000"},
                {"product_id": p_up, "quantity": "3.000", "unit_price": "500.0000"},
            ],
        },
    )
    assert amend.status_code == 200, amend.text
    assert _stock(p_down) == D("18.000")
    assert _stock(p_up) == D("17.000")
    assert _stock(p_drop) == D("20.000")

    # Record partial payment (1000 of 2500).
    pay = api_client.post(
        "/api/v1/payments",
        headers={**headers, **_key()},
        json={
            "customer_id": cust_id,
            "amount": "1000.00",
            "method": "cash",
            "allocation": {
                "strategy": "invoice_specific",
                "allocations": [{"invoice_id": inv_id, "amount": "1000.00"}],
            },
        },
    )
    assert pay.status_code == 200, pay.text

    # Back-date issued_at to 45 days ago using migration_session (tests old-bill path).
    migration_session.execute(
        text("UPDATE invoices SET issued_at = now() - interval '45 days' WHERE id = :id"),
        {"id": inv_id},
    )
    migration_session.commit()

    # Non-owner manager with billing.sale.cancel is STILL blocked by 24h window.
    mgr = create_user(migration_session, tenant, username="mgr-old-cancel", role=SystemRole.MANAGER)
    migration_session.commit()
    mgr_token = api_client.post(
        "/api/v1/auth/login",
        json={
            "username": mgr.username,
            "password": mgr.password,
            "device": {"id": str(mgr.device_id), "label": "Mgr PC"},
        },
    ).json()["access_token"]
    mgr_headers = {
        "Authorization": f"Bearer {mgr_token}",
        "X-Device-Id": str(mgr.device_id),
        "X-Counter-Id": str(tenant.counter_id),
    }
    blocked = api_client.post(
        f"/api/v1/invoices/{inv_id}:cancel",
        headers={**mgr_headers, **_key()},
        json={"reason": "Owner cancelled bill from Credit Bills"},
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "CANCEL_WINDOW_EXPIRED"

    # Owner cancels the 45-day-old edited, partially-paid credit bill cleanly.
    idem = str(uuid.uuid4())
    reason = "Owner cancelled bill from Credit Bills"
    cancel_resp = api_client.post(
        f"/api/v1/invoices/{inv_id}:cancel",
        headers={**headers, "Idempotency-Key": idem},
        json={"reason": reason},
    )
    assert cancel_resp.status_code == 200, cancel_resp.text
    body = cancel_resp.json()
    assert body["status"] == "cancelled"
    assert body["credit_note_id"] is not None
    # Net stock restored EXACTLY to pre-sale 20 for all 3 products (never over-restored!).
    assert _stock(p_down) == D("20.000")
    assert _stock(p_up) == D("20.000")
    assert _stock(p_drop) == D("20.000")

    # Idempotency replay returns the exact same 200 response with zero duplicate writes.
    replay = api_client.post(
        f"/api/v1/invoices/{inv_id}:cancel",
        headers={**headers, "Idempotency-Key": idem},
        json={"reason": reason},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    assert _stock(p_down) == D("20.000")

    # New Idempotency-Key on already-cancelled bill returns 409 INVOICE_ALREADY_CANCELLED.
    second = api_client.post(
        f"/api/v1/invoices/{inv_id}:cancel",
        headers={**headers, **_key()},
        json={"reason": reason},
    )
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "INVOICE_ALREADY_CANCELLED"

    # Exactly 1 credit note, 1 cancellation audit row, revision history preserved, payment kept.
    assert (
        migration_session.execute(
            text("SELECT count(*) FROM credit_notes WHERE original_invoice_id = :id"),
            {"id": inv_id},
        ).scalar_one()
        == 1
    )
    assert (
        migration_session.execute(
            text(
                "SELECT count(*) FROM audit_logs"
                " WHERE entity_id = :id AND action = 'invoice.cancelled' AND reason = :r"
            ),
            {"id": inv_id, "r": reason},
        ).scalar_one()
        == 1
    )
    assert (
        migration_session.execute(
            text("SELECT count(*) FROM invoice_revisions WHERE invoice_id = :id"),
            {"id": inv_id},
        ).scalar_one()
        == 1
    )
    payments = api_client.get(
        "/api/v1/payments", headers=headers, params={"customer_id": cust_id}
    ).json()["items"]
    assert len(payments) == 1
    cc = api_client.get(
        "/api/v1/credit/customers", headers=headers, params={"include_settled": True}
    ).json()["items"]
    assert not any(r["customer"]["id"] == cust_id for r in cc)
    cancelled = api_client.get(
        "/api/v1/invoices", headers=headers, params={"status": "cancelled"}
    ).json()["items"]
    assert any(r["id"] == inv_id and r["cancellation_reason"] == reason for r in cancelled)


# --- 3. Customer deletion & archival restrictions -----------------------------


def test_customer_delete_vs_archive_and_sales_block(
    api_client: TestClient,
    headers: dict[str, str],
    tenant: Tenant,
    migration_session: Session,
) -> None:
    # Unused customer can be permanently deleted.
    unused_id = str(uuid.uuid4())
    r = api_client.put(
        f"/api/v1/customers/{unused_id}",
        headers=headers,
        json={"name": "Disposable Customer", "phone": "9000011111"},
    )
    assert r.status_code == 200, r.text
    st = api_client.get(f"/api/v1/customers/{unused_id}/delete-status", headers=headers)
    assert st.status_code == 200, st.text
    assert st.json()["can_delete"] is True

    deleted = api_client.delete(f"/api/v1/customers/{unused_id}", headers=headers)
    assert deleted.status_code == 204, deleted.text
    assert api_client.get(f"/api/v1/customers/{unused_id}", headers=headers).status_code == 404
    assert (
        migration_session.execute(
            text(
                "SELECT count(*) FROM audit_logs"
                " WHERE entity_id = :id AND action = 'customer.deleted'"
            ),
            {"id": unused_id},
        ).scalar_one()
        == 1
    )

    # Customer with credit bill cannot be permanently deleted, only archived.
    product_id = _create_stocked_item(api_client, headers, name="Cust Archive Part", stock_qty="10")
    active_id = str(uuid.uuid4())
    _finalize_sale(
        api_client,
        headers,
        tenant,
        product_id=product_id,
        sale_type="credit",
        qty="1.000",
        customer={"mode": "new", "customer_id": active_id, "name": "Linked Customer"},
    )
    st2 = api_client.get(f"/api/v1/customers/{active_id}/delete-status", headers=headers).json()
    assert st2["can_delete"] is False
    assert st2["invoice_count"] == 1
    assert D(st2["outstanding"]) == D("500.00")

    blocked = api_client.delete(f"/api/v1/customers/{active_id}", headers=headers)
    assert blocked.status_code == 422, blocked.text

    archived = api_client.post(f"/api/v1/customers/{active_id}:deactivate", headers=headers)
    assert archived.status_code == 204, archived.text

    # Archived customer excluded from directory/search, STILL visible in Credit Bills.
    assert active_id not in [
        c["id"] for c in api_client.get("/api/v1/customers", headers=headers).json()["items"]
    ]
    credit_rows = api_client.get(
        "/api/v1/credit/customers", headers=headers, params={"include_settled": True}
    ).json()["items"]
    assert any(r["customer"]["id"] == active_id for r in credit_rows)

    # Archived customer cannot be selected for a new sale.
    refused_sale = api_client.post(
        "/api/v1/sales:finalize",
        headers={**headers, **_key()},
        json={
            "counter_id": str(tenant.counter_id),
            "sale_type": "credit",
            "lines": [
                {
                    "product_id": product_id,
                    "quantity": "1.000",
                    "unit_price": "500.0000",
                    "price_source": "catalog",
                }
            ],
            "customer": {"mode": "existing", "customer_id": active_id},
            "client_computed_total": "500.00",
        },
    )
    assert refused_sale.status_code == 422, refused_sale.text
    assert "archived" in refused_sale.text.lower()


# --- 4. Product rename preserves identity & invoice snapshots -----------------


def test_rename_product_preserves_attributes_snapshots_and_blocks_duplicates(
    api_client: TestClient,
    headers: dict[str, str],
    tenant: Tenant,
) -> None:
    p1 = _create_stocked_item(
        api_client, headers, name="Old Filter Name", price="320.00", mrp="410.00", stock_qty="15"
    )
    _create_stocked_item(api_client, headers, name="Existing Twin", price="100.00", stock_qty="5")
    _, _, shelf_id = _create_shelf(api_client, headers)
    assert (
        api_client.post(
            f"/api/v1/locations/{shelf_id}/items", headers=headers, json={"product_id": p1}
        ).status_code
        == 204
    )

    inv = _finalize_sale(
        api_client, headers, tenant, product_id=p1, qty="2.000", unit_price="320.0000"
    )

    # Duplicate rename refused.
    dup = api_client.patch(
        f"/api/v1/products/{p1}",
        headers=headers,
        json={"name": "existing twin"},
    )
    assert dup.status_code == 422, dup.text

    # Blank rename refused.
    blank = api_client.patch(f"/api/v1/products/{p1}", headers=headers, json={"name": "   "})
    assert blank.status_code == 422, blank.text

    # Valid rename updates canonical name everywhere current, preserves attributes.
    renamed = api_client.patch(
        f"/api/v1/products/{p1}",
        headers=headers,
        json={"name": "New Filter Name"},
    )
    assert renamed.status_code == 200, renamed.text
    body = renamed.json()
    assert body["id"] == p1
    assert body["name"] == "New Filter Name"
    assert D(body["default_selling_price"]) == D("320.00")
    assert D(body["mrp"]) == D("410.00")
    assert D(body["stock"]["branch_quantity"]) == D("13.000")

    # Visible on shelf & in billing search.
    shelf_items = api_client.get(f"/api/v1/locations/{shelf_id}/items", headers=headers).json()[
        "items"
    ]
    assert any(r["product_id"] == p1 and r["name"] == "New Filter Name" for r in shelf_items)
    search = api_client.get(
        "/api/v1/products/search", headers=headers, params={"query": "New Filter Name"}
    ).json()["items"]
    assert any(r["id"] == p1 for r in search)

    # Issued invoice keeps original snapshot name.
    loaded_inv = api_client.get(f"/api/v1/invoices/{inv['id']}", headers=headers).json()
    assert loaded_inv["items"][0]["product_name_snapshot"] == "Old Filter Name"


# --- 5. Atomic create-and-place product from a shelf --------------------------


def test_create_product_on_shelf_is_atomic_idempotent_and_not_new_item(
    api_client: TestClient,
    headers: dict[str, str],
    cashier_headers: dict[str, str],
    migration_session: Session,
) -> None:
    godam_id, rack_id, shelf_id = _create_shelf(api_client, headers)

    # Cashier lacks catalog.write / inventory.adjust.
    denied = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**cashier_headers, **_key()},
        json={
            "name": "Shelf Auth Test",
            "default_selling_price": "200.00",
            "initial_quantity": "0",
            "reorder_level": "4",
        },
    )
    assert denied.status_code == 403, denied.text

    # Rejects non-shelf location with zero product created.
    for non_shelf in (godam_id, rack_id):
        bad = api_client.post(
            f"/api/v1/locations/{non_shelf}/items:create",
            headers={**headers, **_key()},
            json={
                "name": "Should Not Exist",
                "default_selling_price": "200.00",
                "initial_quantity": "0",
                "reorder_level": "4",
            },
        )
        assert bad.status_code == 422, bad.text
    assert (
        migration_session.execute(
            text("SELECT count(*) FROM products WHERE name = 'Should Not Exist'")
        ).scalar_one()
        == 0
    )

    # Removed sku field is rejected cleanly; missing initial_quantity is rejected.
    rejected_sku = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**headers, **_key()},
        json={
            "name": "Extra Field Rollback",
            "default_selling_price": "200.00",
            "initial_quantity": "5",
            "reorder_level": "4",
            "sku": "GSK-OLD",
        },
    )
    assert rejected_sku.status_code == 422, rejected_sku.text

    missing_qty = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**headers, **_key()},
        json={
            "name": "Missing Qty Rollback",
            "default_selling_price": "200.00",
            "reorder_level": "4",
        },
    )
    assert missing_qty.status_code == 422, missing_qty.text

    # Negative or fractional initial_quantity / reorder_level roll back cleanly.
    for label, overrides in (
        ("Neg Qty Rollback", {"initial_quantity": "-1", "reorder_level": "4"}),
        ("Frac Qty Rollback", {"initial_quantity": "2.5", "reorder_level": "4"}),
        ("Neg Min Rollback", {"initial_quantity": "0", "reorder_level": "-1"}),
        ("Frac Min Rollback", {"initial_quantity": "0", "reorder_level": "1.5"}),
    ):
        bad_val = api_client.post(
            f"/api/v1/locations/{shelf_id}/items:create",
            headers={**headers, **_key()},
            json={
                "name": label,
                "default_selling_price": "200.00",
                **overrides,
            },
        )
        assert bad_val.status_code == 422, f"{label}: {bad_val.text}"
        assert (
            migration_session.execute(
                text("SELECT count(*) FROM products WHERE name = :n"),
                {"n": label},
            ).scalar_one()
            == 0
        )

    # Case A: Valid create with initial_quantity = 0 (no artificial stock movement).
    idem_key = str(uuid.uuid4())
    payload = {
        "name": "Brand New Shelf Gasket",
        "default_selling_price": "150.00",
        "initial_quantity": "0",
        "reorder_level": "4",
        "unit_code": "PCS",
    }
    resp = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**headers, "Idempotency-Key": idem_key},
        json=payload,
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    pid = created["product_id"]
    assert created["sku"] is None
    assert created["mrp"] is None
    assert D(created["stock_quantity"]) == D("0")
    assert D(created["reorder_level"]) == D("4")
    assert created["code"] == "G1R1S1"

    # Idempotency replay returns same product.
    replay = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**headers, "Idempotency-Key": idem_key},
        json=payload,
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["product_id"] == pid

    # Duplicate name refused.
    dup = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**headers, **_key()},
        json=payload,
    )
    assert dup.status_code == 422, dup.text

    # Balance initialized to 0 with zero synthetic stock movements.
    bal_row = migration_session.execute(
        text("SELECT quantity FROM inventory_balances WHERE product_id = :id"),
        {"id": pid},
    ).one()
    assert D(bal_row.quantity) == D("0")
    mv_count = migration_session.execute(
        text("SELECT count(*) FROM stock_movements WHERE product_id = :id"),
        {"id": pid},
    ).scalar_one()
    assert mv_count == 0

    # Not in `New items` / `awaiting-placement`.
    awaiting = api_client.get("/api/v1/locations/awaiting-placement", headers=headers).json()[
        "items"
    ]
    assert pid not in [r["product_id"] for r in awaiting]
    new_items = api_client.get("/api/v1/inventory/new-items", headers=headers).json()["items"]
    assert pid not in [r["product_id"] for r in new_items]

    # Present immediately in Stock -> All items (0 stock), shelf, and Billing search/locations.
    balances = api_client.get("/api/v1/inventory/balances", headers=headers).json()["items"]
    bal = next(r for r in balances if r["product_id"] == pid)
    assert D(bal["quantity"]) == D("0")
    assert bal["mrp"] is None
    assert D(bal["reorder_level"]) == D("4")

    shelf_items = api_client.get(f"/api/v1/locations/{shelf_id}/items", headers=headers).json()[
        "items"
    ]
    assert any(r["product_id"] == pid and D(r["stock_quantity"]) == D("0") for r in shelf_items)

    search = api_client.get(
        "/api/v1/products/search", headers=headers, params={"query": "Brand New Shelf Gasket"}
    ).json()["items"]
    assert any(r["id"] == pid for r in search)

    locs = api_client.get(
        "/api/v1/locations/for-products", headers=headers, params={"product_ids": pid}
    ).json()["items"]
    assert locs[0]["locations"][0]["code"] == "G1R1S1"

    # Stock -> Add Items increases stock cleanly on the same canonical product & keeps placement.
    add_stock = api_client.post(
        "/api/v1/inventory/stock-entries",
        headers={**headers, **_key()},
        json={
            "entries": [
                {
                    "item": "Brand New Shelf Gasket",
                    "price": "150.00",
                    "min_qty": "4",
                    "stock_qty": "8",
                }
            ]
        },
    )
    assert add_stock.status_code == 200, add_stock.text
    assert add_stock.json()["items"][0]["product_id"] == pid
    assert add_stock.json()["items"][0]["created"] is False
    assert D(add_stock.json()["items"][0]["quantity_after"]) == D("8")

    shelf_after = api_client.get(f"/api/v1/locations/{shelf_id}/items", headers=headers).json()[
        "items"
    ]
    assert any(r["product_id"] == pid and D(r["stock_quantity"]) == D("8") for r in shelf_after)

    # Case B: Valid create with initial_quantity = 25, reorder_level = 5.
    idem_key_25 = str(uuid.uuid4())
    payload_25 = {
        "name": "Shelf Bearing 25",
        "default_selling_price": "420.00",
        "mrp": "500.00",
        "initial_quantity": "25",
        "reorder_level": "5",
        "unit_code": "PCS",
    }
    resp_25 = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**headers, "Idempotency-Key": idem_key_25},
        json=payload_25,
    )
    assert resp_25.status_code == 201, resp_25.text
    created_25 = resp_25.json()
    pid_25 = created_25["product_id"]
    assert created_25["sku"] is None
    assert D(created_25["mrp"]) == D("500")
    assert D(created_25["stock_quantity"]) == D("25")
    assert D(created_25["reorder_level"]) == D("5")
    assert created_25["code"] == "G1R1S1"

    # Idempotency replay does not duplicate product, balance, or opening stock movement.
    replay_25 = api_client.post(
        f"/api/v1/locations/{shelf_id}/items:create",
        headers={**headers, "Idempotency-Key": idem_key_25},
        json=payload_25,
    )
    assert replay_25.status_code == 201, replay_25.text
    assert replay_25.json()["product_id"] == pid_25

    bal_25_rows = migration_session.execute(
        text("SELECT quantity FROM inventory_balances WHERE product_id = :id"),
        {"id": pid_25},
    ).all()
    assert len(bal_25_rows) == 1
    assert D(bal_25_rows[0].quantity) == D("25")

    mv_25_rows = migration_session.execute(
        text(
            "SELECT quantity_delta, balance_after, reason, source_type, source_id"
            " FROM stock_movements WHERE product_id = :id"
        ),
        {"id": pid_25},
    ).all()
    assert len(mv_25_rows) == 1
    assert D(mv_25_rows[0].quantity_delta) == D("25")
    assert D(mv_25_rows[0].balance_after) == D("25")
    assert mv_25_rows[0].reason == "opening"
    assert mv_25_rows[0].source_type == "shelf_create"
    assert str(mv_25_rows[0].source_id) == pid_25

    audit_25 = migration_session.execute(
        text(
            "SELECT count(*) FROM audit_logs"
            " WHERE entity_id = :id AND action = 'inventory.adjusted'"
        ),
        {"id": pid_25},
    ).scalar_one()
    assert audit_25 == 1

    # Visible with 25 in Stock -> All items, shelf, and Billing search/locations.
    balances_25 = api_client.get("/api/v1/inventory/balances", headers=headers).json()["items"]
    bal_25 = next(r for r in balances_25 if r["product_id"] == pid_25)
    assert D(bal_25["quantity"]) == D("25")
    assert D(bal_25["reorder_level"]) == D("5")
    assert D(bal_25["mrp"]) == D("500")

    shelf_items_25 = api_client.get(f"/api/v1/locations/{shelf_id}/items", headers=headers).json()[
        "items"
    ]
    assert any(
        r["product_id"] == pid_25 and D(r["stock_quantity"]) == D("25") for r in shelf_items_25
    )

    # Not in `New items` / `awaiting-placement`.
    awaiting_25 = api_client.get("/api/v1/locations/awaiting-placement", headers=headers).json()[
        "items"
    ]
    assert pid_25 not in [r["product_id"] for r in awaiting_25]
    new_items_25 = api_client.get("/api/v1/inventory/new-items", headers=headers).json()["items"]
    assert pid_25 not in [r["product_id"] for r in new_items_25]

    # Stock movement history API exposes the opening +25 movement.
    hist_25 = api_client.get(
        f"/api/v1/inventory/movements?product_id={pid_25}", headers=headers
    ).json()["items"]
    assert len(hist_25) == 1
    assert D(hist_25[0]["quantity_delta"]) == D("25")
    assert hist_25[0]["reason"] == "opening"
