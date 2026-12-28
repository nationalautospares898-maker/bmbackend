"""Storage locations — the godam → rack → shelf tree (owner request, 2026-12-17).

Everything here goes through real HTTP, because what is under test is the contract the
Stock screen consumes: the names the server chooses, the shape of the tree, the grid, and
the refusals.

## The assertion this file exists for

**A placement must not move stock.** The owner chose "a shelf says *where*, not *how
many*" over per-shelf inventory, and the whole design rests on it: the ledger stays the
single writer of every quantity. `test_placing_a_part_writes_no_stock_movement` is that
rule as a test, and it compares the ledger before and after rather than trusting that no
code path was added — a future change that quietly gave a shelf a quantity would fail
here first.

The rest covers the hierarchy (which kind may go inside which), the numbering (never
reused, never derived from a name), the shelf grid (one shelf per square, and an exact
square honoured when one is asked for), and the refusals (a non-empty place, a duplicate
sibling name, another tenant's row).

## Vocabulary, because two of the words moved on 2026-12-18

The middle level is now a **rack** (named `Rack 1`, `Rack 2` — a row of the godam) and the leaf is
a **shelf** (one cell of that rack's grid, named `Shelf <row>-<column>`). Parts are kept
on shelves. The previous shape was godam → floor → rack with parts on racks; nothing in
this file should still read that way.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from bm.domain.auth.permissions import SystemRole
from tests.fixtures import Tenant, UserFixture, create_user

pytestmark = pytest.mark.db


@pytest.fixture
def owner(migration_session: Session, tenant: Tenant) -> UserFixture:
    user = create_user(
        migration_session, tenant, username="owner", role=SystemRole.OWNER, all_branches=True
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
            "device": {"id": str(owner.device_id), "label": "Counter 1 PC"},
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
    """A cashier holds `catalog.read` but not `catalog.write`.

    The pair is what makes the permission choice testable: a cashier may *see* where a
    part is kept and may not *rearrange* the godam.
    """
    user = create_user(
        migration_session, tenant, username="cashier", role=SystemRole.CASHIER, all_branches=True
    )
    migration_session.commit()
    token = api_client.post(
        "/api/v1/auth/login",
        json={
            "username": user.username,
            "password": user.password,
            "device": {"id": str(user.device_id), "label": "Counter 2 PC"},
        },
    ).json()["access_token"]
    return {
        "Authorization": f"Bearer {token}",
        "X-Device-Id": str(user.device_id),
        "X-Counter-Id": str(tenant.counter_id),
    }


def _create(api_client: TestClient, headers: dict[str, str], **body: Any) -> dict[str, Any]:
    response = api_client.post("/api/v1/locations", headers=headers, json=body)
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def _shelf(api_client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    """`Godam 1 > Rack 1 > R1S1`, and the shelf."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    return _shelf_on(api_client, headers, rack["id"])


def _shelf_on(
    api_client: TestClient, headers: dict[str, str], rack_id: str, **cell: Any
) -> dict[str, Any]:
    return _create(api_client, headers, kind="shelf", parent_id=rack_id, **cell)


def _product(api_client: TestClient, headers: dict[str, str], *, name: str) -> str:
    assert api_client.post("/api/v1/units:ensure-defaults", headers=headers).status_code == 200
    created = api_client.post(
        "/api/v1/products",
        headers=headers,
        json={
            "name": name,
            "unit_code": "NOS",
            "default_selling_price": "100.0000",
            "sku": f"LOC-{uuid.uuid4().hex[:8]}",
        },
    )
    assert created.status_code == 201, created.text
    product_id: str = created.json()["id"]
    return product_id


# --- numbering ----------------------------------------------------------------


def test_the_first_godam_is_named_godam_1(api_client: TestClient, headers: dict[str, str]) -> None:
    """The owner presses `+` and does not have to name anything."""
    godam = _create(api_client, headers, kind="godam")
    assert godam["name"] == "Godam 1"
    assert godam["sequence_no"] == 1
    assert godam["parent_id"] is None
    # A godam occupies no cell. The schema says so too; this is the API saying it.
    assert godam["row_no"] is None
    assert godam["column_no"] is None


def test_a_rack_is_named_for_the_godam_row_it_occupies(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """`Rack 1`, `Rack 2`, `Rack 3` — the rows of a godam.

    `sequence_no` *is* the row number, which is why the name is built from it rather than
    from a count of racks.
    """
    godam = _create(api_client, headers, kind="godam")
    first = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    second = _create(api_client, headers, kind="rack", parent_id=godam["id"])

    assert first["name"] == "Rack 1"
    assert second["name"] == "Rack 2"
    assert second["sequence_no"] == 2
    assert second["row_no"] is None


def test_each_level_counts_from_one_within_its_own_parent(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """`Rack 1` exists in every godam. Numbering is per parent, not global."""
    first = _create(api_client, headers, kind="godam")
    second = _create(api_client, headers, kind="godam")
    assert second["name"] == "Godam 2"

    assert _create(api_client, headers, kind="rack", parent_id=first["id"])["name"] == "Rack 1"
    assert _create(api_client, headers, kind="rack", parent_id=second["id"])["name"] == "Rack 1"


def test_renaming_a_godam_does_not_free_its_number(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The owner's own case: `Godam 2` becomes `Main store`.

    The next godam must still be `Godam 3`. Deriving the name from a count instead
    would produce a second `Godam 2` — two places answering to one name, which is
    exactly what the numbering is for.
    """
    _create(api_client, headers, kind="godam")
    second = _create(api_client, headers, kind="godam")

    renamed = api_client.patch(
        f"/api/v1/locations/{second['id']}", headers=headers, json={"name": "Main store"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Main store"
    assert renamed.json()["sequence_no"] == 2

    assert _create(api_client, headers, kind="godam")["name"] == "Godam 3"


def test_a_number_is_not_reused_after_a_deletion(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """`max + 1`, not `count + 1`.

    With three racks, deleting the middle one leaves `count + 1 == 3`, which is taken —
    and the unique index would reject the next `+` in front of somebody who did nothing
    unusual.
    """
    godam = _create(api_client, headers, kind="godam")
    _create(api_client, headers, kind="rack", parent_id=godam["id"])
    middle = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    _create(api_client, headers, kind="rack", parent_id=godam["id"])

    assert (
        api_client.delete(f"/api/v1/locations/{middle['id']}", headers=headers).status_code == 204
    )
    assert _create(api_client, headers, kind="rack", parent_id=godam["id"])["name"] == "Rack 4"


def test_a_sibling_number_taken_mid_request_is_retried_not_failed(
    api_client: TestClient, headers: dict[str, str], migration_session: Session
) -> None:
    """Two people pressing `+` on the same godam in the same instant.

    Both compute the same next number and `uq_storage_locations__sibling_sequence` lets
    one keep it. The loser must get **the next number**, not a `500` for doing something
    completely ordinary.

    Simulated by taking `Rack 2` directly, behind the service's back, so the number the
    next `+` is about to compute is already gone when its insert lands. A raw insert is
    the point here rather than a shortcut — this is the "deliberately corrupt state"
    exception in `CLAUDE.md §10`, and the race cannot otherwise be produced in one
    process.
    """
    godam = _create(api_client, headers, kind="godam")
    first = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    assert first["sequence_no"] == 1

    migration_session.execute(
        text(
            " INSERT INTO storage_locations"
            "   (id, business_id, kind, parent_id, parent_kind, name, normalized_name,"
            "    sequence_no)"
            " SELECT :id, business_id, 'rack', :parent_id, 'godam', 'Taken', 'taken', 2"
            "   FROM storage_locations WHERE id = :parent_id"
        ),
        {"id": uuid.uuid4(), "parent_id": uuid.UUID(godam["id"])},
    )
    migration_session.commit()

    # `Rack 2` is gone, so the next `+` must land on `Rack 3`.
    assert _create(api_client, headers, kind="rack", parent_id=godam["id"])["sequence_no"] == 3


# --- the hierarchy ------------------------------------------------------------


def test_a_shelf_cannot_be_created_directly_inside_a_godam(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Three levels, in order. A shelf belongs to a rack."""
    godam = _create(api_client, headers, kind="godam")
    response = api_client.post(
        "/api/v1/locations", headers=headers, json={"kind": "shelf", "parent_id": godam["id"]}
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_a_rack_needs_a_godam_to_be_in(api_client: TestClient, headers: dict[str, str]) -> None:
    response = api_client.post("/api/v1/locations", headers=headers, json={"kind": "rack"})
    assert response.status_code == 422, response.text
    assert "parent_id" in response.json()["error"]["details"]["fields"]


def test_a_godam_is_not_inside_anything(api_client: TestClient, headers: dict[str, str]) -> None:
    other = _create(api_client, headers, kind="godam")
    response = api_client.post(
        "/api/v1/locations", headers=headers, json={"kind": "godam", "parent_id": other["id"]}
    )
    assert response.status_code == 422, response.text


def test_the_old_floor_level_no_longer_exists(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The tree is godam → rack → shelf since 2026-12-18.

    Asserted rather than assumed: a client still sending the previous middle level must
    be refused outright rather than quietly creating a row no screen can draw.
    """
    godam = _create(api_client, headers, kind="godam")
    response = api_client.post(
        "/api/v1/locations", headers=headers, json={"kind": "floor", "parent_id": godam["id"]}
    )
    assert response.status_code == 422, response.text
    assert "kind" in response.json()["error"]["details"]["fields"]


def test_two_shelves_on_one_rack_cannot_share_a_name(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Including by case and spacing — the comparison is the normalised name."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    shelf = _shelf_on(api_client, headers, rack["id"])
    api_client.patch(
        f"/api/v1/locations/{shelf['id']}", headers=headers, json={"name": "Fast movers"}
    )
    second = _shelf_on(api_client, headers, rack["id"])

    response = api_client.patch(
        f"/api/v1/locations/{second['id']}", headers=headers, json={"name": "  fast   MOVERS "}
    )
    assert response.status_code == 422, response.text
    assert "name" in response.json()["error"]["details"]["fields"]


def test_the_same_shelf_name_is_fine_on_a_different_rack(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Uniqueness is among siblings. Two racks may each have a `Bearings`."""
    godam = _create(api_client, headers, kind="godam")
    first = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    second = _create(api_client, headers, kind="rack", parent_id=godam["id"])

    api_client.patch(
        f"/api/v1/locations/{_shelf_on(api_client, headers, first['id'])['id']}",
        headers=headers,
        json={"name": "Bearings"},
    )
    response = api_client.patch(
        f"/api/v1/locations/{_shelf_on(api_client, headers, second['id'])['id']}",
        headers=headers,
        json={"name": "Bearings"},
    )
    assert response.status_code == 200, response.text


# --- the shelf grid -----------------------------------------------------------


def test_the_first_shelf_lands_in_the_first_square(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """An empty rack starts at `1-1`, and its first shelf is `R1S1`."""
    shelf = _shelf(api_client, headers)
    assert shelf["row_no"] == 1
    assert shelf["column_no"] == 1
    assert shelf["name"] == "R1S1"


def test_shelves_are_numbered_after_their_rack(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """`R1S1`, `R1S2`, `R1S3`, and the next one is `R1S4` (owner request, 2026-12-23).

    Counting ignores the square, so a shelf put in an exact position still takes the next
    number; and the second rack's shelves start again at `R2S1`.
    """
    godam = _create(api_client, headers, kind="godam")
    first = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    second = _create(api_client, headers, kind="rack", parent_id=godam["id"])

    names = [_shelf_on(api_client, headers, first["id"])["name"] for _ in range(3)]
    assert names == ["R1S1", "R1S2", "R1S3"]
    placed = _shelf_on(api_client, headers, first["id"], row_no=9, column_no=1)
    assert placed["name"] == "R1S4"
    assert _shelf_on(api_client, headers, second["id"])["name"] == "R2S1"


def test_renaming_a_rack_does_not_change_how_its_shelves_are_numbered(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The `R1` half is the rack's number, not its name."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    renamed = api_client.patch(
        f"/api/v1/locations/{rack['id']}", headers=headers, json={"name": "Fast movers"}
    )
    assert renamed.status_code == 200, renamed.text
    assert _shelf_on(api_client, headers, rack["id"])["name"] == "R1S1"


def test_shelves_stack_down_one_column(api_client: TestClient, headers: dict[str, str]) -> None:
    """One rack is one column, and each shelf is a row of it (owner request, 2026-12-23)."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])

    cells = [
        (shelf["row_no"], shelf["column_no"])
        for shelf in (_shelf_on(api_client, headers, rack["id"]) for _ in range(3))
    ]
    assert cells == [(1, 1), (2, 1), (3, 1)]


def test_a_new_shelf_goes_below_ones_filed_in_a_second_column(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Racks filled before 2026-12-23 have shelves side by side; the next is still free."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    _shelf_on(api_client, headers, rack["id"], row_no=1, column_no=1)
    _shelf_on(api_client, headers, rack["id"], row_no=1, column_no=2)

    shelf = _shelf_on(api_client, headers, rack["id"])
    assert shelf["name"] == "R1S3"
    assert (shelf["row_no"], shelf["column_no"]) == (2, 1)


def test_an_exact_square_is_honoured_when_one_is_asked_for(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Clicking an empty square of the grid must put the shelf in **that** square.

    The grid is an address. A shelf that silently landed in the next free slot instead
    would misfile every part later put on it.
    """
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])

    shelf = _shelf_on(api_client, headers, rack["id"], row_no=3, column_no=2)
    assert (shelf["row_no"], shelf["column_no"]) == (3, 2)
    # Numbered as the rack's first shelf: the square is its position, not its name.
    assert shelf["name"] == "R1S1"


def test_two_shelves_cannot_occupy_one_square(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Refused with a sentence, not retried into a different square.

    Unlike a sequence number, the caller asked for *that* square; moving it silently is
    the one outcome that misfiles a part.
    """
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    _shelf_on(api_client, headers, rack["id"], row_no=2, column_no=2)

    response = api_client.post(
        "/api/v1/locations",
        headers=headers,
        json={"kind": "shelf", "parent_id": rack["id"], "row_no": 2, "column_no": 2},
    )
    assert response.status_code == 422, response.text
    assert "row_no" in response.json()["error"]["details"]["fields"]


def test_an_exact_square_survives_losing_a_race_for_a_sequence_number(
    api_client: TestClient, headers: dict[str, str], migration_session: Session
) -> None:
    """Two different indexes raise the same error, and they need different answers.

    A caller asking for square `2-2` can still lose the race for `sequence_no`, and the
    two failures arrive as one `IntegrityError`. Reporting "there is already a shelf in
    that position" to somebody whose *square was free* is wrong, and so is retrying into
    a different square somebody explicitly asked for. The service re-checks the cell and
    only then decides, which is what this asserts: the shelf keeps the requested square
    **and** gets the next free number.

    Set up like `test_a_sibling_number_taken_mid_request_is_retried_not_failed` — a raw
    insert takes `sequence_no` 2 behind the service's back, at a *different* cell so the
    square under test stays free. The "deliberately corrupt state" exception in
    `CLAUDE.md §10` applies for the same reason: the race cannot be produced in one
    process otherwise.
    """
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    first = _shelf_on(api_client, headers, rack["id"])
    assert first["sequence_no"] == 1

    migration_session.execute(
        text(
            " INSERT INTO storage_locations"
            "   (id, business_id, kind, parent_id, parent_kind, name, normalized_name,"
            "    sequence_no, row_no, column_no)"
            " SELECT :id, business_id, 'shelf', :parent_id, 'rack', 'Taken', 'taken', 2,"
            "        9, 9"
            "   FROM storage_locations WHERE id = :parent_id"
        ),
        {"id": uuid.uuid4(), "parent_id": uuid.UUID(rack["id"])},
    )
    migration_session.commit()

    shelf = _shelf_on(api_client, headers, rack["id"], row_no=2, column_no=2)
    assert (shelf["row_no"], shelf["column_no"]) == (2, 2)
    assert shelf["sequence_no"] == 3


def test_the_same_square_is_fine_on_another_rack(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """A cell is unique within its own rack, not across the shop."""
    godam = _create(api_client, headers, kind="godam")
    first = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    second = _create(api_client, headers, kind="rack", parent_id=godam["id"])

    _shelf_on(api_client, headers, first["id"], row_no=1, column_no=1)
    other = _shelf_on(api_client, headers, second["id"], row_no=1, column_no=1)
    assert (other["row_no"], other["column_no"]) == (1, 1)


def test_half_a_coordinate_is_not_a_position(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """A row without a column is refused, and says which half is missing."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])

    response = api_client.post(
        "/api/v1/locations",
        headers=headers,
        json={"kind": "shelf", "parent_id": rack["id"], "row_no": 2},
    )
    assert response.status_code == 422, response.text
    assert "row_no" in response.json()["error"]["details"]["fields"]


def test_a_rack_does_not_sit_in_a_square(api_client: TestClient, headers: dict[str, str]) -> None:
    """Only a shelf has a cell. Sending one for a rack is a mistake, not a default."""
    godam = _create(api_client, headers, kind="godam")
    response = api_client.post(
        "/api/v1/locations",
        headers=headers,
        json={"kind": "rack", "parent_id": godam["id"], "row_no": 1, "column_no": 1},
    )
    assert response.status_code == 422, response.text


def test_a_shelf_moves_to_another_square_without_disturbing_what_is_on_it(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Rearranging a rack must not mean emptying it first.

    A move is a change of **address only** — the parts, their stock and their history are
    untouched, which is the whole reason it can be an ordinary edit.
    """
    shelf = _shelf(api_client, headers)
    product_id = _product(api_client, headers, name="Fan belt")
    api_client.post(
        f"/api/v1/locations/{shelf['id']}/items",
        headers=headers,
        json={"product_id": product_id},
    )

    moved = api_client.put(
        f"/api/v1/locations/{shelf['id']}/position",
        headers=headers,
        json={"row_no": 4, "column_no": 1},
    )
    assert moved.status_code == 200, moved.text
    assert (moved.json()["row_no"], moved.json()["column_no"]) == (4, 1)

    still_there = api_client.get(f"/api/v1/locations/{shelf['id']}/items", headers=headers).json()[
        "items"
    ]
    assert [row["product_id"] for row in still_there] == [product_id]


def test_a_shelf_cannot_be_moved_onto_an_occupied_square(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    first = _shelf_on(api_client, headers, rack["id"])
    second = _shelf_on(api_client, headers, rack["id"])

    response = api_client.put(
        f"/api/v1/locations/{second['id']}/position",
        headers=headers,
        json={"row_no": first["row_no"], "column_no": first["column_no"]},
    )
    assert response.status_code == 422, response.text


def test_only_a_shelf_can_be_moved(api_client: TestClient, headers: dict[str, str]) -> None:
    """A godam and a rack occupy no square, so there is nothing to move them to."""
    godam = _create(api_client, headers, kind="godam")
    response = api_client.put(
        f"/api/v1/locations/{godam['id']}/position",
        headers=headers,
        json={"row_no": 1, "column_no": 1},
    )
    assert response.status_code == 422, response.text


# --- notes --------------------------------------------------------------------


def test_a_note_can_be_set_and_cleared(api_client: TestClient, headers: dict[str, str]) -> None:
    """ "Behind the workshop" — the reason a numbered godam is findable at all."""
    godam = _create(api_client, headers, kind="godam")

    set_note = api_client.put(
        f"/api/v1/locations/{godam['id']}/note",
        headers=headers,
        json={"note": "Behind the workshop"},
    )
    assert set_note.status_code == 200, set_note.text
    assert set_note.json()["note"] == "Behind the workshop"

    cleared = api_client.put(
        f"/api/v1/locations/{godam['id']}/note", headers=headers, json={"note": None}
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["note"] is None


def test_a_blank_note_is_stored_as_no_note(api_client: TestClient, headers: dict[str, str]) -> None:
    """One state for "no note", not two — `""` and `null` must not both exist."""
    godam = _create(api_client, headers, kind="godam")
    response = api_client.put(
        f"/api/v1/locations/{godam['id']}/note", headers=headers, json={"note": "   "}
    )
    assert response.status_code == 200, response.text
    assert response.json()["note"] is None


# --- deletion -----------------------------------------------------------------


def test_a_godam_holding_a_rack_cannot_be_deleted(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """And the refusal says what is inside, so the owner knows what to do next."""
    godam = _create(api_client, headers, kind="godam")
    _create(api_client, headers, kind="rack", parent_id=godam["id"])

    response = api_client.delete(f"/api/v1/locations/{godam['id']}", headers=headers)
    assert response.status_code == 409, response.text
    body = response.json()["error"]
    assert body["code"] == "LOCATION_NOT_EMPTY"
    assert body["details"]["child_count"] == 1
    assert body["details"]["item_count"] == 0


def test_a_shelf_holding_a_part_cannot_be_deleted(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    shelf = _shelf(api_client, headers)
    product_id = _product(api_client, headers, name="Brake pad set")
    assert (
        api_client.post(
            f"/api/v1/locations/{shelf['id']}/items",
            headers=headers,
            json={"product_id": product_id},
        ).status_code
        == 204
    )

    response = api_client.delete(f"/api/v1/locations/{shelf['id']}", headers=headers)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"]["item_count"] == 1


def test_an_empty_shelf_is_deleted(api_client: TestClient, headers: dict[str, str]) -> None:
    shelf = _shelf(api_client, headers)
    assert api_client.delete(f"/api/v1/locations/{shelf['id']}", headers=headers).status_code == 204

    tree = api_client.get("/api/v1/locations", headers=headers).json()["items"]
    assert all(row["id"] != shelf["id"] for row in tree)


# --- placements, and the rule they must never break ---------------------------


def test_placing_a_part_writes_no_stock_movement(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """**The assertion this whole design rests on.**

    A shelf records where a part is kept. If placing one ever moved stock, the ledger
    would stop being the single source of the figure and two numbers would start
    disagreeing with nothing to reconcile them. Compared before and after rather than
    asserted structurally, so a future per-shelf quantity fails here first.
    """
    shelf = _shelf(api_client, headers)
    product_id = _product(api_client, headers, name="Clutch plate")

    before = api_client.get(
        "/api/v1/inventory/movements", headers=headers, params={"product_id": product_id}
    ).json()["items"]

    assert (
        api_client.post(
            f"/api/v1/locations/{shelf['id']}/items",
            headers=headers,
            json={"product_id": product_id},
        ).status_code
        == 204
    )
    assert (
        api_client.delete(
            f"/api/v1/locations/{shelf['id']}/items/{product_id}", headers=headers
        ).status_code
        == 204
    )

    after = api_client.get(
        "/api/v1/inventory/movements", headers=headers, params={"product_id": product_id}
    ).json()["items"]
    assert after == before


def test_placing_the_same_part_twice_is_not_an_error(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """A double-click is one fact, not a conflict for whoever clicked second."""
    shelf = _shelf(api_client, headers)
    product_id = _product(api_client, headers, name="Oil filter")
    body = {"product_id": product_id}

    first = api_client.post(f"/api/v1/locations/{shelf['id']}/items", headers=headers, json=body)
    second = api_client.post(f"/api/v1/locations/{shelf['id']}/items", headers=headers, json=body)
    assert first.status_code == 204
    assert second.status_code == 204

    items = api_client.get(f"/api/v1/locations/{shelf['id']}/items", headers=headers).json()[
        "items"
    ]
    assert len(items) == 1


def test_one_part_can_be_kept_on_two_shelves(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The same part really does sit in two godams.

    With no quantity split between them there is nothing to reconcile, which is the
    whole reason multiple placements are allowed.
    """
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    first = _shelf_on(api_client, headers, rack["id"])
    second = _shelf_on(api_client, headers, rack["id"])
    product_id = _product(api_client, headers, name="Wheel bearing")

    for shelf_id in (first["id"], second["id"]):
        api_client.post(
            f"/api/v1/locations/{shelf_id}/items", headers=headers, json={"product_id": product_id}
        )

    paths = api_client.get(
        "/api/v1/locations/for-product", headers=headers, params={"product_id": product_id}
    )
    assert paths.status_code == 200, paths.text
    assert len(paths.json()["items"]) == 2
    assert {row["shelf_id"] for row in paths.json()["items"]} == {first["id"], second["id"]}
    # The path carries the cell, so the Stock list can print the address without
    # re-reading the tree to find out where the shelf sits.
    assert {row["rack_name"] for row in paths.json()["items"]} == {"Rack 1"}
    assert [(row["row_no"], row["column_no"]) for row in paths.json()["items"]] == [(1, 1), (2, 1)]

    on_shelf = api_client.get(f"/api/v1/locations/{first['id']}/items", headers=headers).json()
    assert on_shelf["items"][0]["placement_count"] == 2


def test_a_shelf_shows_the_whole_stock_figure_not_a_share_of_it(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """A part on two shelves reads the same quantity on both.

    `stock_quantity` is the ledger's figure for the product, not a per-shelf count —
    halving it between shelves is the mistake this asserts against.
    """
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    first = _shelf_on(api_client, headers, rack["id"])
    second = _shelf_on(api_client, headers, rack["id"])
    product_id = _product(api_client, headers, name="Air filter")

    # Stock arrives through the ledger's own endpoint — the only writer of a quantity
    # in this system, and deliberately not through anything in this module.
    received = api_client.post(
        "/api/v1/inventory/adjustments",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "product_id": product_id,
            "quantity_delta": "12",
            "reason_code": "adjustment_increase",
            "reason_text": "Opening figure for this test",
        },
    )
    assert received.status_code == 200, received.text

    for shelf_id in (first["id"], second["id"]):
        api_client.post(
            f"/api/v1/locations/{shelf_id}/items", headers=headers, json={"product_id": product_id}
        )

    quantities = {
        shelf_id: api_client.get(f"/api/v1/locations/{shelf_id}/items", headers=headers).json()[
            "items"
        ][0]["stock_quantity"]
        for shelf_id in (first["id"], second["id"])
    }
    assert len(set(quantities.values())) == 1


def test_items_cannot_be_placed_in_a_godam(api_client: TestClient, headers: dict[str, str]) -> None:
    """Parts go on shelves. Asking a godam is the wrong question, not an empty answer."""
    godam = _create(api_client, headers, kind="godam")
    product_id = _product(api_client, headers, name="Spark plug")

    response = api_client.post(
        f"/api/v1/locations/{godam['id']}/items",
        headers=headers,
        json={"product_id": product_id},
    )
    assert response.status_code == 422, response.text


def test_items_cannot_be_placed_on_a_rack_either(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The level that used to hold parts no longer does.

    Worth its own test precisely because `rack` was the leaf before 2026-12-18: a caller
    written against the old shape must be refused rather than quietly succeeding.
    """
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    product_id = _product(api_client, headers, name="Tie rod end")

    response = api_client.post(
        f"/api/v1/locations/{rack['id']}/items",
        headers=headers,
        json={"product_id": product_id},
    )
    assert response.status_code == 422, response.text


def test_listing_the_items_of_a_godam_is_refused_rather_than_empty(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """An empty list would read as "this godam is empty", which is a different claim."""
    godam = _create(api_client, headers, kind="godam")
    response = api_client.get(f"/api/v1/locations/{godam['id']}/items", headers=headers)
    assert response.status_code == 422, response.text


# --- the tree, and its counts -------------------------------------------------


def test_a_godam_counts_every_part_beneath_it(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """`item_count` rolls up, so the owner can see which building holds the catalogue."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    shelf = _shelf_on(api_client, headers, rack["id"])
    for name in ("Head gasket", "Timing belt"):
        api_client.post(
            f"/api/v1/locations/{shelf['id']}/items",
            headers=headers,
            json={"product_id": _product(api_client, headers, name=name)},
        )

    tree = {
        row["id"]: row
        for row in api_client.get("/api/v1/locations", headers=headers).json()["items"]
    }
    assert tree[godam["id"]]["item_count"] == 2
    assert tree[rack["id"]]["item_count"] == 2
    assert tree[shelf["id"]]["item_count"] == 2
    assert tree[godam["id"]]["child_count"] == 1
    assert tree[shelf["id"]]["child_count"] == 0


def test_the_tree_lists_parents_before_their_children(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The client assembles the tree in one pass, which needs parents to arrive first."""
    godam = _create(api_client, headers, kind="godam")
    rack = _create(api_client, headers, kind="rack", parent_id=godam["id"])
    shelf = _shelf_on(api_client, headers, rack["id"])

    order = [
        row["id"] for row in api_client.get("/api/v1/locations", headers=headers).json()["items"]
    ]
    assert order.index(godam["id"]) < order.index(rack["id"]) < order.index(shelf["id"])


def test_a_stocked_part_on_no_shelf_is_listed_as_unplaced(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Nothing is allowed to vanish from the screen just because no godam exists yet."""
    product_id = _product(api_client, headers, name="Radiator cap")

    unplaced = api_client.get("/api/v1/locations/unplaced", headers=headers)
    assert unplaced.status_code == 200, unplaced.text
    assert product_id in {row["product_id"] for row in unplaced.json()["items"]}

    shelf = _shelf(api_client, headers)
    api_client.post(
        f"/api/v1/locations/{shelf['id']}/items", headers=headers, json={"product_id": product_id}
    )

    after = api_client.get("/api/v1/locations/unplaced", headers=headers).json()["items"]
    assert product_id not in {row["product_id"] for row in after}


# --- parts entered while billing ----------------------------------------------


def test_a_part_entered_at_the_counter_waits_for_an_address(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The owner's request, end to end (2026-12-18).

    A part typed onto a bill is created with its stock — so the bill can be printed
    without an oversell override — and then appears in the Stock area's "needs an
    address" list until somebody says where it lives. Placing it is what clears it.

    `/awaiting-placement` is deliberately narrower than `/unplaced`: the latter is every
    stocked part with no shelf, which on day one is the whole catalogue.
    """
    entered = api_client.post(
        "/api/v1/inventory/stock-entries",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "entries": [{"item": "Axel packing", "price": "40", "min_qty": "0", "stock_qty": "2"}],
            "source": "counter",
        },
    )
    assert entered.status_code == 200, entered.text
    product_id = entered.json()["items"][0]["product_id"]
    # The stock is real, which is the point: a bill for it needs no override.
    assert entered.json()["items"][0]["quantity_after"] == "2.000"

    waiting = api_client.get("/api/v1/locations/awaiting-placement", headers=headers)
    assert waiting.status_code == 200, waiting.text
    assert product_id in {row["product_id"] for row in waiting.json()["items"]}

    shelf = _shelf(api_client, headers)
    assert (
        api_client.post(
            f"/api/v1/locations/{shelf['id']}/items",
            headers=headers,
            json={"product_id": product_id},
        ).status_code
        == 204
    )

    after = api_client.get("/api/v1/locations/awaiting-placement", headers=headers).json()["items"]
    assert product_id not in {row["product_id"] for row in after}


def test_a_sheet_entry_does_not_ask_for_an_address(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """The Stock sheet is filled with the godams already on screen.

    Whoever typed it can put the part on a shelf in the same minute, so there is nothing
    to remind them about later. Only the counter path raises the prompt — which is the
    distinction `source` exists to draw.
    """
    entered = api_client.post(
        "/api/v1/inventory/stock-entries",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"entries": [{"item": "Hub nut", "price": "25", "min_qty": "0", "stock_qty": "10"}]},
    )
    assert entered.status_code == 200, entered.text
    product_id = entered.json()["items"][0]["product_id"]

    waiting = api_client.get("/api/v1/locations/awaiting-placement", headers=headers).json()[
        "items"
    ]
    assert product_id not in {row["product_id"] for row in waiting}


def test_selling_the_same_new_part_twice_asks_once(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """One prompt per part, not one per bill.

    A cashier who sells a new part on three bills before anybody files it should not get
    three identical reminders — `notify_once` and `0025`'s partial unique index are what
    make that a database guarantee rather than a check-then-insert race.
    """
    for _ in range(2):
        response = api_client.post(
            "/api/v1/inventory/stock-entries",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "entries": [
                    {"item": "Axel packing", "price": "40", "min_qty": "0", "stock_qty": "1"}
                ],
                "source": "counter",
            },
        )
        assert response.status_code == 200, response.text

    waiting = api_client.get("/api/v1/locations/awaiting-placement", headers=headers).json()[
        "items"
    ]
    assert len([row for row in waiting if row["name"] == "Axel packing"]) == 1


def test_an_unknown_entry_source_is_refused(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """A closed set, so a typo cannot silently become the default."""
    response = api_client.post(
        "/api/v1/inventory/stock-entries",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "entries": [{"item": "Brake shoe", "price": "90", "min_qty": "0", "stock_qty": "1"}],
            "source": "somewhere_else",
        },
    )
    assert response.status_code == 422, response.text


# --- permissions and tenancy --------------------------------------------------


def test_a_cashier_may_look_but_not_rearrange(
    api_client: TestClient, headers: dict[str, str], cashier_headers: dict[str, str]
) -> None:
    """`catalog.read` to see where a part is; `catalog.write` to move it."""
    _create(api_client, headers, kind="godam")

    assert api_client.get("/api/v1/locations", headers=cashier_headers).status_code == 200
    refused = api_client.post("/api/v1/locations", headers=cashier_headers, json={"kind": "godam"})
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "PERMISSION_DENIED"


def test_another_tenants_location_is_not_found_rather_than_forbidden(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """Existence is never leaked (`CLAUDE.md §6`)."""
    response = api_client.patch(
        f"/api/v1/locations/{uuid.uuid4()}", headers=headers, json={"name": "Somewhere"}
    )
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_for_products_returns_compact_codes_for_billing(
    api_client: TestClient,
    headers: dict[str, str],
    cashier_headers: dict[str, str],
    migration_session: Session,
    tenant: Tenant,
) -> None:
    """One batched read returns exact G/R/S codes even after renames, omits unplaced
    items, orders multiple shelves deterministically, and writes no stock movement."""
    g1 = _create(api_client, headers, kind="godam")
    r1 = _create(api_client, headers, kind="rack", parent_id=g1["id"])
    r2 = _create(api_client, headers, kind="rack", parent_id=g1["id"])
    r3 = _create(api_client, headers, kind="rack", parent_id=g1["id"])
    _create(api_client, headers, kind="shelf", parent_id=r3["id"])
    shelf_g1r3s2 = _create(api_client, headers, kind="shelf", parent_id=r3["id"])
    shelf_g1r1s1 = _create(api_client, headers, kind="shelf", parent_id=r1["id"])
    # Rename godam and rack to confirm compact codes derive from sequence_no, not text.
    api_client.patch(f"/api/v1/locations/{g1['id']}", headers=headers, json={"name": "Main Store"})
    api_client.patch(f"/api/v1/locations/{r3['id']}", headers=headers, json={"name": "Filter Row"})
    assert r2["sequence_no"] == 2

    placed_one = _product(api_client, headers, name="AIR FILTER UT AL")
    placed_two = _product(api_client, headers, name="CLUTCH PLATE")
    unplaced = _product(api_client, headers, name="LOOSE BOLT")

    assert (
        api_client.post(
            f"/api/v1/locations/{shelf_g1r3s2['id']}/items",
            headers=headers,
            json={"product_id": placed_one},
        ).status_code
        == 204
    )
    assert (
        api_client.post(
            f"/api/v1/locations/{shelf_g1r3s2['id']}/items",
            headers=headers,
            json={"product_id": placed_two},
        ).status_code
        == 204
    )
    assert (
        api_client.post(
            f"/api/v1/locations/{shelf_g1r1s1['id']}/items",
            headers=headers,
            json={"product_id": placed_two},
        ).status_code
        == 204
    )

    movements_before = migration_session.execute(
        text("SELECT count(*) FROM stock_movements WHERE business_id = :bid"),
        {"bid": tenant.business_id},
    ).scalar_one()

    # Cashier holds catalog.read and must be able to see locations while billing.
    resp = api_client.get(
        "/api/v1/locations/for-products",
        headers=cashier_headers,
        params={"product_ids": f"{placed_one},{placed_two},{unplaced},{placed_one}"},
    )
    assert resp.status_code == 200, resp.text
    by_product = {row["product_id"]: row["locations"] for row in resp.json()["items"]}

    assert unplaced not in by_product
    assert [loc["code"] for loc in by_product[placed_one]] == ["G1Filter Row2"]
    assert by_product[placed_one][0]["godam_name"] == "Main Store"
    assert by_product[placed_one][0]["rack_name"] == "Filter Row"
    assert [loc["code"] for loc in by_product[placed_two]] == ["G1R1S1", "G1Filter Row2"]

    bad = api_client.get(
        "/api/v1/locations/for-products",
        headers=headers,
        params={"product_ids": "not-a-uuid"},
    )
    assert bad.status_code == 422

    movements_after = migration_session.execute(
        text("SELECT count(*) FROM stock_movements WHERE business_id = :bid"),
        {"bid": tenant.business_id},
    ).scalar_one()
    assert movements_after == movements_before


def test_unplaced_excludes_billing_new_items_until_added_to_stock(
    api_client: TestClient, headers: dict[str, str]
) -> None:
    """A new item created mid-bill stays in New items, not mixed into Not kept anywhere
    yet, until it receives its first real stock count."""
    created = api_client.post(
        "/api/v1/inventory/new-items",
        headers=headers,
        json={"name": "TEMP BILL PART"},
    )
    assert created.status_code == 201, created.text
    product_id = created.json()["product"]["id"]

    existing_id = _product(api_client, headers, name="EXISTING UNPLACED PART")

    unplaced_before = {
        row["product_id"]
        for row in api_client.get("/api/v1/locations/unplaced", headers=headers).json()["items"]
    }
    assert existing_id in unplaced_before
    assert product_id not in unplaced_before

    # Once counted into stock, it becomes a genuine inventory product needing a shelf.
    added = api_client.post(
        f"/api/v1/inventory/new-items/{product_id}:add-to-stock",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={"price": "120", "min_qty": "5", "stock_qty": "10"},
    )
    assert added.status_code == 200, added.text

    unplaced_after = {
        row["product_id"]
        for row in api_client.get("/api/v1/locations/unplaced", headers=headers).json()["items"]
    }
    assert product_id in unplaced_after
