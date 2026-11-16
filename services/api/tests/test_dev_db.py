"""`scripts/dev_db.py`: the dev identities `mise run dev:db` seeds a database with."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.adapters.dev_identity import DEFAULT_FIXTURES


def _load_dev_db():
    """The isolated-database script, loaded from its file as the task runs it."""
    path = Path(__file__).parents[3] / "scripts" / "dev_db.py"
    spec = importlib.util.spec_from_file_location("ge_test_dev_db", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def test_every_dev_identity_is_a_user_row_after_seeding(session) -> None:
    """Zero's authorize reads the dev header's identity back from `users`; an unseeded
    database answered it 401 (walk of 2026-11-16). A second seed adds nothing."""
    dev_db = _load_dev_db()

    await dev_db.seed_identities(session)
    await dev_db.seed_identities(session)

    for expected in DEFAULT_FIXTURES:
        found = await DatabasePrincipalRepository.read_principal(
            session, expected.user_id
        )
        assert found is not None, expected.user_id
        assert (found.role, found.capabilities, found.display_name) == (
            expected.role,
            expected.capabilities,
            expected.display_name,
        )


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            "postgresql+asyncpg://ge-dev@/ge",
            "Non-local databases require the in-process Cloud SQL connector",
        ),
        (
            "postgresql+asyncpg://ge:ge@10.20.0.3:5432/ge_test_eq_03",
            "Non-local databases require the in-process Cloud SQL connector",
        ),
        (
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_dev",
            "Local Zero requires a ge_test database",
        ),
    ],
)
def test_a_database_that_is_not_a_loopback_ge_test_one_is_not_seeded(
    capsys: pytest.CaptureFixture[str], url: str, message: str
) -> None:
    """The refusal of `mise run dev:zero` and `dev:zero:drop`, before any connection:
    a connection attempt to these would raise rather than print it."""
    dev_db = _load_dev_db()

    assert dev_db.main([url]) == 1

    assert message in capsys.readouterr().out
