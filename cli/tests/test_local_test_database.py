"""The one check of which database URLs a throwaway-database script may open."""

import pytest

from scripts.local_test_database import is_local_test_database

ASYNC = ("postgresql+asyncpg", "postgresql+psycopg")
ANY = ("postgresql", *ASYNC)


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_x",
        "postgresql+psycopg://ge:ge@127.0.0.1/ge_test",
        "postgresql+asyncpg://ge:ge@[::1]:5432/ge_test_a1",
    ],
)
def test_a_local_ge_test_url_through_a_listed_scheme_is_accepted(dsn: str) -> None:
    """Each local host and each listed scheme passes."""
    assert is_local_test_database(dsn, ASYNC)


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql+asyncpg://ge:ge@db.example.com/ge_test_x",
        "postgresql+asyncpg://ge:ge@localhost/ge",
        "postgresql+asyncpg://ge:ge@localhost/ge_test_x/y",
        "postgresql+asyncpg://ge:ge@localhost/ge_test_X",
        "postgresql+asyncpg://ge:ge@localhost/ge_test_x?host=/s",
        "postgresql+asyncpg://ge:ge@localhost/ge_test_x#frag",
        "mysql://ge:ge@localhost/ge_test_x",
    ],
)
def test_a_remote_host_another_database_or_a_suffix_is_refused(dsn: str) -> None:
    """The host, the name, the path, a query, a fragment and the scheme each refuse."""
    assert not is_local_test_database(dsn, ANY)


def test_the_caller_chooses_which_schemes_count() -> None:
    """A bare postgresql URL passes for the Zero gate and not for the timing script."""
    dsn = "postgresql://ge:ge@localhost/ge_test_x"
    assert is_local_test_database(dsn, ANY)
    assert not is_local_test_database(dsn, ASYNC)
