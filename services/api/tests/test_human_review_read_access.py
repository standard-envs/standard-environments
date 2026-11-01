"""Document reads release their request transaction before touching the CAS."""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_human_reviews import EDITOR, OWNER, VIEWER, _cohort, _open

from ge_api.db.tables import User
from ge_api.deps import get_session
from ge_api.testing import as_user
from ge_core.ports.identity import Role


@pytest.fixture
async def read_cohort(client, isolated_engine, monkeypatch, bundle_storage, api_app):
    """Use real request sessions so a held transaction cannot hide behind savepoints."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    requests = []

    async def session_override():
        """Retain request session handles only for transaction-lifetime assertions."""
        async with factory() as request:
            requests.append(request)
            yield request
            await request.commit()

    api_app.dependency_overrides[get_session] = session_override
    async with factory() as seed:
        seed.add_all(
            User(user_id=name, role=role)
            for name, role in (
                (OWNER, Role.CONTRIBUTOR),
                (EDITOR, Role.CONTRIBUTOR),
                (VIEWER, Role.LAB),
                ("dev-admin", Role.ADMIN),
            )
        )
        await seed.commit()
        benchmark_id, group_id, task_id, _ = await _cohort(
            client, seed, None, monkeypatch, bundle_storage, api_app
        )
        await seed.commit()
    path, opened = await _open(client, group_id, task_id, user=EDITOR)
    saved = await client.put(
        path + "/decision",
        json={
            "presentation_id": opened["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "read-evidence",
            "outcome": "skip",
        },
        headers=as_user(EDITOR),
    )
    assert saved.status_code == 200, saved.text
    return factory, requests, benchmark_id, path, opened


@pytest.mark.parametrize("document", ["original", "revised", "redline", "evidence"])
async def test_document_reads_release_request_transaction_during_cas(
    client, read_cohort, monkeypatch, bundle_storage, document
):
    """Every CAS-backed route closes its request transaction before bulk reads."""
    _, requests, _, path, opened = read_cohort
    original = bundle_storage.open_reader
    calls = 0

    def reader(digest, **options):
        """Assert transaction release at the exact shared CAS entrypoint."""
        nonlocal calls
        calls += 1
        assert not requests[-1].in_transaction()
        return original(digest, **options)

    monkeypatch.setattr(bundle_storage, "open_reader", reader)
    candidate = opened["candidates"][0]["candidate_id"]
    suffix = "evidence" if document == "evidence" else f"documents/{document}"
    response = await client.get(
        f"{path}/candidates/{candidate}/{suffix}", headers=as_user(EDITOR)
    )
    assert response.status_code == 200, response.text
    assert calls == 1
    if document == "evidence":
        assert response.json()["changes"] == {"explanation": "private explanation"}
    else:
        assert response.text == f"<p>Synthetic {document}</p>"
        assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["Cache-Control"] == "private, no-store"
