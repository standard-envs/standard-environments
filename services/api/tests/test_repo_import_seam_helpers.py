"""The two `repo_imports` helpers every other test patches out as a seam."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables.repo_sources import RepoSource
from ge_api.db.tables.tasks import ValidityGateResult
from ge_api.services import repo_imports as imports
from ge_api.services.repo_sources import ManifestReport

DIGEST = "a" * 64
REASON = "the version failed the server's schema check, so it does not run"


def _report(path: str | None, status: str = "found") -> ManifestReport:
    """One eval-set report carrying only the path a choice reads."""
    return ManifestReport(status, path=path)


def _source() -> RepoSource:
    """A connected repository whose identity the helper only forwards."""
    return RepoSource(
        source_id=uuid4(),
        owner_id="user-1",
        installation_id=14,
        github_repo_id=25,
        full_name="example/evals",
        default_branch="main",
        github_user_id=36,
    )


def _gate(task_id, schema_valid: bool) -> ValidityGateResult:
    """A gate row in the shape a version's check writes."""
    return ValidityGateResult(
        task_id=task_id,
        digest=DIGEST,
        nop_reward=0.0,
        oracle_reward=1.0,
        nop_exceptions=0,
        oracle_exceptions=0,
        canary_present=True,
        schema_valid=schema_valid,
        quality_check_passed=True,
        passed=schema_valid,
    )


async def test_chosen_set_returns_the_named_set_and_resolves_every_report(
    monkeypatch,
) -> None:
    """The named set comes back, and every report is resolved, not only it."""
    source = _source()
    reports = [_report("alpha/se.toml"), _report("beta/se.toml")]
    read = AsyncMock(return_value=reports)
    resolve = AsyncMock()
    monkeypatch.setattr(imports, "read_sets", read)
    monkeypatch.setattr(imports, "resolve_legacy", resolve)
    session, github = object(), object()

    chosen = await imports.chosen_set(session, source, github, "beta/se.toml")

    assert chosen is reports[1]
    read.assert_awaited_once_with(session, source, github)
    resolve.assert_awaited_once_with(session, source.source_id, reports)


async def test_a_refused_pick_raises_before_legacy_is_resolved(monkeypatch) -> None:
    """A set the repository has no report for raises, and resolves nothing."""
    read = AsyncMock(return_value=[_report("alpha/se.toml")])
    resolve = AsyncMock()
    monkeypatch.setattr(imports, "read_sets", read)
    monkeypatch.setattr(imports, "resolve_legacy", resolve)

    with pytest.raises(imports.RepoImportRefused, match="alpha/se.toml"):
        await imports.chosen_set(object(), _source(), object(), "missing/se.toml")
    resolve.assert_not_awaited()


async def test_resolve_legacy_runs_only_after_the_pick_succeeds(monkeypatch) -> None:
    """A refused pick never reaches `resolve_legacy`, so it follows the pick."""
    order: list[str] = []

    async def read_sets(*args: object) -> list[ManifestReport]:
        """Record the read, which happens before either step."""
        del args
        order.append("read")
        return [_report("alpha/se.toml")]

    async def resolve_legacy(*args: object) -> None:
        """Record where the resolve sits relative to the pick."""
        del args
        order.append("resolve")

    def pick_set(reports: list[ManifestReport], path: str | None) -> ManifestReport:
        """Record the pick, then refuse it."""
        del reports, path
        order.append("pick")
        raise imports.RepoImportRefused("refused")

    monkeypatch.setattr(imports, "read_sets", read_sets)
    monkeypatch.setattr(imports, "resolve_legacy", resolve_legacy)
    monkeypatch.setattr(imports, "pick_set", pick_set)

    with pytest.raises(imports.RepoImportRefused):
        await imports.chosen_set(object(), _source(), object(), "alpha/se.toml")
    assert order == ["read", "pick"]


@pytest.mark.parametrize(
    ("row", "expected"),
    [(False, REASON), (True, None), (None, None)],
)
async def test_schema_reason_follows_the_gate_rows_flag(row, expected) -> None:
    """A failing schema check names the reason; a passing one, or none, does not."""
    task_id = uuid4()
    gate = None if row is None else _gate(task_id, row)
    seen: list[tuple[object, object]] = []

    async def get(model: object, key: object) -> ValidityGateResult | None:
        """Record what the helper asks the session for."""
        seen.append((model, key))
        return gate

    reason = await imports._schema_reason(SimpleNamespace(get=get), task_id)

    assert reason == expected
    assert seen == [(ValidityGateResult, task_id)]
