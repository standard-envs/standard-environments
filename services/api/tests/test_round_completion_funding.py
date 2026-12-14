"""A completion must count toward the round it funds."""

from typing import Any
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import aliased

from ge_api.db.tables import UserCredential
from ge_api.services.round_completion import _agent_kinds, _usable
from ge_core.models.credential import CredentialKind, CredentialProvider


def _funding_sql(kind: Any, harness: Any) -> str:
    """Compile the choice or pooled-source filter without running a query."""
    terms = _usable(
        MagicMock(user_id="caller"), CredentialProvider.OPENAI, kind, harness=harness
    )
    return str(
        sa.and_(*terms).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@pytest.mark.parametrize(
    "kind", [CredentialKind.API_KEY, CredentialKind.OAUTH_SUBSCRIPTION]
)
def test_native_round_accepts_native_keys_and_logins_only(kind: CredentialKind) -> None:
    """A proxy trial has its own model identity even for the same Codex slug."""
    source = UserCredential(provider=CredentialProvider.OPENAI, kind=kind)
    assert set(_agent_kinds("codex", source)) == {
        CredentialKind.API_KEY,
        CredentialKind.OAUTH_SUBSCRIPTION,
    }
    sql = _funding_sql(kind, "codex")
    assert "user_credentials.kind IN ('oauth_subscription', 'api_key')" in sql
    assert "'api_proxy'" not in sql


def test_proxy_round_requires_a_proxy() -> None:
    """Do not spend a native key on a round only a proxy trial can fill."""
    source = UserCredential(
        provider=CredentialProvider.OPENAI, kind=CredentialKind.API_PROXY
    )
    assert _agent_kinds("codex", source) == (CredentialKind.API_PROXY,)
    sql = _funding_sql(source.kind, "codex")
    assert "user_credentials.kind = 'api_proxy'" in sql
    assert "user_credentials.kind IN" not in sql


def test_pooled_round_checks_source_before_allowing_another_kind() -> None:
    """Source ranking gets an SQL column for the original kind."""
    source = aliased(UserCredential, name="source")
    sql = _funding_sql(source.kind, sa.column("harness"))
    assert "user_credentials.kind = source.kind" in sql
    assert "source.kind != 'api_proxy'" in sql
    assert "'api_key', 'api_proxy'" not in sql
