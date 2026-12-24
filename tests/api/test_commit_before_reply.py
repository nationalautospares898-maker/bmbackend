"""A write is committed **before** the client is told it worked.

FastAPI ends a `yield` dependency after the response has been sent unless told otherwise.
With the commit in that dependency, the shop was told "saved" first and the row was saved
second: a list reloaded at once could miss the change just made, and a commit that failed
would have failed after a bill was already reported as recorded.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from bm.domain.auth.permissions import SystemRole
from tests.fixtures import Tenant, create_user

pytestmark = pytest.mark.db

API = "/api/v1"


def test_a_commit_that_fails_is_never_reported_as_success(
    api_client: TestClient,
    migration_session: Session,
    tenant: Tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = create_user(
        migration_session, tenant, username="commitowner", role=SystemRole.OWNER, all_branches=True
    )
    login = api_client.post(
        f"{API}/auth/login",
        json={
            "username": user.username,
            "password": user.password,
            "device": {"id": str(user.device_id), "label": "Counter PC"},
        },
    )
    headers = {
        "Authorization": f"Bearer {login.json()['access_token']}",
        "X-Device-Id": str(user.device_id),
    }

    def refuse(_session: Session) -> None:
        raise RuntimeError("the database went away at commit")

    with monkeypatch.context() as broken:
        broken.setattr(Session, "commit", refuse)
        response = api_client.post(
            f"{API}/mechanics", headers=headers, json={"name": "Never Saved"}
        )
    assert response.status_code == 500, response.text

    listed = api_client.get(f"{API}/mechanics", headers=headers, params={"query": "Never Saved"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"] == []
