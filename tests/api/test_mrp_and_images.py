"""Tests for Product MRP, ImageKit product images, and renamed-rack location codes."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from bm.config import Settings
from bm.domain.auth.permissions import Permission, SystemRole
from bm.domain.catalog.images import ImageServiceUnavailable, ProductImageService
from bm.domain.shared.context import AuthContext
from bm.infra.imagekit import ImageKitProvider, detect_image_mime
from tests.fixtures import Tenant, UserFixture, create_user

pytestmark = pytest.mark.db


@pytest.fixture
def owner(migration_session: Session, tenant: Tenant) -> UserFixture:
    user = create_user(
        migration_session, tenant, username="owner-mrp", role=SystemRole.OWNER, all_branches=True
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
            "device": {"id": str(owner.device_id), "label": "Counter MRP PC"},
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
        username="cashier-mrp",
        role=SystemRole.CASHIER,
        all_branches=True,
    )
    migration_session.commit()
    token = api_client.post(
        "/api/v1/auth/login",
        json={
            "username": user.username,
            "password": user.password,
            "device": {"id": str(user.device_id), "label": "Cashier MRP PC"},
        },
    ).json()["access_token"]
    return {
        "Authorization": f"Bearer {token}",
        "X-Device-Id": str(user.device_id),
        "X-Counter-Id": str(tenant.counter_id),
    }


# Minimal valid 1x1 PNG and JPEG magic bytes for upload validation tests.
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _create_stocked_product(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    price: str = "250",
    mrp: str | None = None,
    stock_qty: str = "10",
) -> str:
    row: dict[str, Any] = {
        "item": name,
        "price": price,
        "min_qty": "2",
        "stock_qty": stock_qty,
    }
    if mrp is not None:
        row["mrp"] = mrp
    resp = client.post(
        "/api/v1/inventory/stock-entries",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"entries": [row]},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["items"][0]["product_id"])


def test_mrp_crud_reminder_and_billing_independence(
    api_client: TestClient,
    headers: dict[str, str],
    tenant: Tenant,
) -> None:
    # Existing / new product without MRP keeps mrp=None (never copies selling price).
    pid_missing = _create_stocked_product(
        api_client, headers, name="AIR FILTER MRP MISS", price="300"
    )
    pid_with = _create_stocked_product(
        api_client, headers, name="BRAKE PAD MRP SET", price="450", mrp="520"
    )

    bal = api_client.get("/api/v1/inventory/balances", headers=headers)
    assert bal.status_code == 200, bal.text
    body = bal.json()
    by_id = {row["product_id"]: row for row in body["items"]}
    assert by_id[pid_missing]["mrp"] is None
    assert float(by_id[pid_missing]["default_selling_price"]) == 300.0
    assert float(by_id[pid_with]["mrp"]) == 520.0
    assert body["missing_mrp_count"] >= 1

    missing_only = api_client.get(
        "/api/v1/inventory/balances",
        headers=headers,
        params={"missing_mrp_only": "true"},
    ).json()["items"]
    missing_ids = {row["product_id"] for row in missing_only}
    assert pid_missing in missing_ids
    assert pid_with not in missing_ids

    # Negative MRP rejected.
    bad = api_client.patch(f"/api/v1/products/{pid_missing}", headers=headers, json={"mrp": "-10"})
    assert bad.status_code == 422

    # Editing MRP does not change selling price.
    upd = api_client.patch(f"/api/v1/products/{pid_missing}", headers=headers, json={"mrp": "380"})
    assert upd.status_code == 200, upd.text
    assert float(upd.json()["mrp"]) == 380.0
    assert float(upd.json()["default_selling_price"]) == 300.0

    # Editing selling price does not change MRP (omitting mrp keeps 380).
    upd_price = api_client.patch(
        f"/api/v1/products/{pid_missing}",
        headers=headers,
        json={"default_selling_price": "315"},
    )
    assert upd_price.status_code == 200, upd_price.text
    assert float(upd_price.json()["default_selling_price"]) == 315.0
    assert float(upd_price.json()["mrp"]) == 380.0

    # Clearing MRP explicitly sets it back to null and restores the reminder count.
    cleared = api_client.patch(
        f"/api/v1/products/{pid_missing}", headers=headers, json={"mrp": None}
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["mrp"] is None
    count_before_delete = api_client.get("/api/v1/inventory/balances", headers=headers).json()[
        "missing_mrp_count"
    ]

    # Deleting a missing-MRP product removes it from the reminder count.
    assert (
        api_client.post(f"/api/v1/products/{pid_missing}:deactivate", headers=headers).status_code
        == 204
    )
    count_after_delete = api_client.get("/api/v1/inventory/balances", headers=headers).json()[
        "missing_mrp_count"
    ]
    assert count_after_delete == count_before_delete - 1

    # Restoring brings it back into the reminder count.
    assert (
        api_client.post(f"/api/v1/products/{pid_missing}:restore", headers=headers).status_code
        == 204
    )
    count_after_restore = api_client.get("/api/v1/inventory/balances", headers=headers).json()[
        "missing_mrp_count"
    ]
    assert count_after_restore == count_before_delete

    # Missing MRP must NEVER block billing finalisation.
    sale = api_client.post(
        "/api/v1/sales:finalize",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "counter_id": str(tenant.counter_id),
            "sale_type": "cash",
            "lines": [
                {
                    "product_id": pid_missing,
                    "quantity": "1",
                    "unit_price": "315",
                    "price_source": "catalog",
                }
            ],
            "header": {"customer_name": "Walk-in MRP Test"},
            "client_computed_total": "315.00",
            "payment": {"method": "cash", "amount": "315.00"},
        },
    )
    assert sale.status_code == 201, sale.text


def test_location_codes_use_renamed_rack_names_consistently(
    api_client: TestClient,
    headers: dict[str, str],
) -> None:
    g1 = api_client.post("/api/v1/locations", headers=headers, json={"kind": "godam"}).json()
    r1 = api_client.post(
        "/api/v1/locations", headers=headers, json={"kind": "rack", "parent_id": g1["id"]}
    ).json()
    r2 = api_client.post(
        "/api/v1/locations", headers=headers, json={"kind": "rack", "parent_id": g1["id"]}
    ).json()
    # Create shelves 1..3 under r1, and 1..4 under r2
    shelves_r1 = [
        api_client.post(
            "/api/v1/locations", headers=headers, json={"kind": "shelf", "parent_id": r1["id"]}
        ).json()
        for _ in range(3)
    ]
    shelves_r2 = [
        api_client.post(
            "/api/v1/locations", headers=headers, json={"kind": "shelf", "parent_id": r2["id"]}
        ).json()
        for _ in range(4)
    ]

    p1 = _create_stocked_product(
        api_client, headers, name="RACK RENAME PART 1", price="100", mrp="150"
    )
    p2 = _create_stocked_product(api_client, headers, name="RACK RENAME PART 2", price="200")
    assert (
        api_client.post(
            f"/api/v1/locations/{shelves_r1[2]['id']}/items",
            headers=headers,
            json={"product_id": p1},
        ).status_code
        == 204
    )
    assert (
        api_client.post(
            f"/api/v1/locations/{shelves_r2[3]['id']}/items",
            headers=headers,
            json={"product_id": p2},
        ).status_code
        == 204
    )

    # Default un-renamed racks keep G{g}R{r}S{s}.
    def codes_for(pid: str) -> list[str]:
        batch = api_client.get(
            "/api/v1/locations/for-products", headers=headers, params={"product_ids": pid}
        ).json()["items"]
        single = api_client.get(
            "/api/v1/locations/for-product", headers=headers, params={"product_id": pid}
        ).json()["items"]
        batch_codes = [loc["code"] for row in batch for loc in row["locations"]]
        single_codes = [loc["code"] for loc in single]
        assert batch_codes == single_codes
        return batch_codes

    g_no = g1["sequence_no"]
    assert codes_for(p1) == [f"G{g_no}R{r1['sequence_no']}S3"]
    assert codes_for(p2) == [f"G{g_no}R{r2['sequence_no']}S4"]

    # Rename Rack 1 -> A and Rack 2 -> B.
    assert (
        api_client.patch(
            f"/api/v1/locations/{r1['id']}", headers=headers, json={"name": "A"}
        ).status_code
        == 200
    )
    assert (
        api_client.patch(
            f"/api/v1/locations/{r2['id']}", headers=headers, json={"name": "B"}
        ).status_code
        == 200
    )
    assert codes_for(p1) == [f"G{g_no}A3"]
    assert codes_for(p2) == [f"G{g_no}B4"]

    # Rename Rack 1 from A -> C; placement, stock and MRP stay intact.
    assert (
        api_client.patch(
            f"/api/v1/locations/{r1['id']}", headers=headers, json={"name": "C"}
        ).status_code
        == 200
    )
    assert codes_for(p1) == [f"G{g_no}C3"]
    shelf_items = api_client.get(
        f"/api/v1/locations/{shelves_r1[2]['id']}/items", headers=headers
    ).json()["items"]
    assert shelf_items[0]["product_id"] == p1
    assert float(shelf_items[0]["stock_quantity"]) == 10.0
    assert float(shelf_items[0]["mrp"]) == 150.0


def test_imagekit_provider_endpoints_and_failure_safety(
    api_client: TestClient,
    headers: dict[str, str],
    cashier_headers: dict[str, str],
    api_settings: Settings,
    migration_session: Session,
    owner: UserFixture,
    tenant: Tenant,
) -> None:
    pid = _create_stocked_product(api_client, headers, name="IMAGE TEST PART", price="199")

    # Unconfigured server cleanly reports configured=False and refuses uploads with 503.
    listing = api_client.get(f"/api/v1/products/{pid}/images", headers=cashier_headers)
    assert listing.status_code == 200, listing.text
    assert listing.json()["configured"] is False
    assert listing.json()["items"] == []

    unconf_auth = api_client.get(f"/api/v1/products/{pid}/images/upload-auth", headers=headers)
    assert unconf_auth.status_code == 503

    unconf_upload = api_client.post(
        f"/api/v1/products/{pid}/images",
        headers=headers,
        files={"file": ("part.png", _TINY_PNG, "image/png")},
    )
    assert unconf_upload.status_code == 503

    # Cashier lacks catalog.write -> refused.
    cashier_upload = api_client.post(
        f"/api/v1/products/{pid}/images",
        headers=cashier_headers,
        files={"file": ("part.png", _TINY_PNG, "image/png")},
    )
    assert cashier_upload.status_code == 403

    # Magic-byte detection works and rejects disguised text.
    assert detect_image_mime(_TINY_PNG) == "image/png"
    assert detect_image_mime(b"not an image") is None

    # Full provider lifecycle with mocked ImageKit HTTP transport (no network).
    uploaded_ids: list[str] = []
    deleted_ids: list[str] = []
    fail_next_delete = {"flag": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url).endswith("/files/upload"):
            fid = f"ik_{uuid.uuid4().hex[:12]}"
            uploaded_ids.append(fid)
            return httpx.Response(
                200,
                json={
                    "fileId": fid,
                    "filePath": f"/nas-products/{fid}.png",
                    "url": f"https://ik.imagekit.io/demo/{fid}.png",
                    "thumbnailUrl": f"https://ik.imagekit.io/demo/tr:n-ik_ml_thumbnail/{fid}.png",
                    "fileType": "image",
                    "width": 100,
                    "height": 100,
                    "size": len(_TINY_PNG),
                },
            )
        if request.method == "DELETE":
            fid = request.url.path.rsplit("/", 1)[-1]
            if fail_next_delete["flag"]:
                return httpx.Response(500, text="boom")
            deleted_ids.append(fid)
            return httpx.Response(204)
        return httpx.Response(404)

    provider = ImageKitProvider(
        public_key="public_test_key",
        private_key="private_test_secret_value",
        url_endpoint="https://ik.imagekit.io/demo",
        transport=httpx.MockTransport(handler),
    )

    # Signed upload auth uses exact HMAC-SHA1(private_key, token + expire).
    auth = provider.build_upload_auth(folder="/nas-products/test")
    expected_sig = hmac.new(
        b"private_test_secret_value",
        f"{auth.token}{auth.expire}".encode(),
        hashlib.sha1,
    ).hexdigest()
    assert auth.signature == expected_sig
    assert "private_test_secret_value" not in json.dumps(dataclasses.asdict(auth))

    ctx = AuthContext(
        user_id=owner.id,
        business_id=tenant.business_id,
        branch_id=tenant.branch_id,
        counter_id=tenant.counter_id,
        device_id=owner.device_id,
        role="owner",
        permissions=frozenset({Permission.CATALOG_READ, Permission.CATALOG_WRITE}),
        token_id="test-image-token",
    )
    svc = ProductImageService(migration_session, api_settings, provider=provider)
    img1 = svc.upload_image(
        ctx, uuid.UUID(pid), data=_TINY_PNG, filename="first.png", declared_mime_type="image/png"
    )
    img2 = svc.upload_image(
        ctx, uuid.UUID(pid), data=_TINY_PNG, filename="second.png", declared_mime_type="image/png"
    )
    migration_session.commit()

    # Summaries reflect 2 images and primary thumbnail in both Stock & Inventory APIs.
    listed = svc.list_images(ctx, uuid.UUID(pid))
    assert [i.id for i in listed] == [img1.id, img2.id]
    assert img1.thumbnail_url == f"{img1.url}?tr=w-320,h-320,c-at_max"
    assert img1.image_format == "png"
    summaries = svc.summaries_for_products(ctx, [uuid.UUID(pid)])
    assert summaries[uuid.UUID(pid)].image_count == 2

    # ImageKit delete failure preserves DB row so no orphan occurs.
    fail_next_delete["flag"] = True
    with pytest.raises(ImageServiceUnavailable, match="ImageKit refused"):
        svc.delete_image(ctx, uuid.UUID(pid), img1.id)
    count_after_fail = migration_session.execute(
        text("SELECT count(*) FROM product_images WHERE product_id = :pid"),
        {"pid": uuid.UUID(pid)},
    ).scalar_one()
    assert count_after_fail == 2

    # Deleting img1 succeeds and leaves img2 intact.
    fail_next_delete["flag"] = False
    svc.delete_image(ctx, uuid.UUID(pid), img1.id)
    migration_session.commit()
    assert deleted_ids == [img1.provider_file_id]
    remaining = svc.list_images(ctx, uuid.UUID(pid))
    assert [i.id for i in remaining] == [img2.id]
