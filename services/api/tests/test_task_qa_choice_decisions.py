"""Decisions that turn retained executions into comparison choices."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.engine import RowMapping

from ge_api.leaderboard_budget import (
    MAX_AGGREGATION_CELLS,
    MAX_READ_ROWS,
    LeaderboardCapacityExceeded,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.task_qa_choices import (
    _configuration_key,
    _configured_agents,
    _execution_choice,
    _execution_choices,
    _is_model,
    _matches_configuration,
    _model_fields,
)
from ge_core.ports.runner import RunStatus

DIGEST = "sha256:" + "ab" * 32
TRIAL_DIGEST = "sha256:" + "cd" * 32


def _group() -> LeaderboardModelGroupDefinition:
    """One model group with the identity columns _is_model compares."""
    return LeaderboardModelGroupDefinition(
        model_provider="openai",
        model_name="gpt-6-luna",
        reasoning_effort="high",
        group_id=uuid4(),
        name="Luna",
        task_version_from=1,
        task_version_to=1,
        harness_versions={},
    )


def _as_rows(rows: list[dict[str, object]]) -> list[RowMapping]:
    """Plain dicts stand in for the mappings the execution query would return."""
    return cast(list[RowMapping], rows)


def _choice(**overrides: object) -> dict[str, object]:
    """One execution identity for _is_model."""
    values: dict[str, object] = {
        "model_provider": "openai",
        "model_name": "gpt-6-luna",
        "reasoning_effort": "high",
    }
    values.update(overrides)
    return values


def _row(**overrides: object) -> dict[str, object]:
    """One retained execution row, already grouped with its job."""
    run_id, job_id, trial_id, task_id = uuid4(), uuid4(), uuid4(), uuid4()
    values: dict[str, object] = {
        "run_id": run_id,
        "created_at": datetime(2026, 1, 2, tzinfo=UTC),
        "job_id": job_id,
        "status": RunStatus.SUCCEEDED,
        "job_config": {"agents": [{"name": "codex", "model_name": "gpt-6-luna"}]},
        "task_id": task_id,
        "task_org": "acme",
        "task_name": "widget",
        "task_version": 3,
        "job_task_digest": DIGEST,
        "trial_id": trial_id,
        "agent_name": "codex",
        "model_name": "gpt-6-luna",
        "model_provider": None,
        "resolved_model_name": None,
        "agent_version": None,
        "evaluation_config": {},
        "trial_task_digest": TRIAL_DIGEST,
        "trial_visible": True,
    }
    values.update(overrides)
    return values


def test_only_the_exact_provider_model_and_effort_is_that_group() -> None:
    """A group matches one identity; a different effort is a different group."""
    group = _group()
    assert _is_model(_choice(), group) is True
    assert _is_model(_choice(model_provider="other"), group) is False
    assert _is_model(_choice(model_name="gpt-6-terra"), group) is False
    assert _is_model(_choice(reasoning_effort="low"), group) is False


def test_blank_and_non_string_agent_names_are_skipped() -> None:
    """An old config entry with no harness name is not a choice."""
    agents = _configured_agents(
        {
            "agents": [
                "codex",
                {"name": "", "model_name": "gpt-6-luna"},
                {"name": "codex", "model_name": "gpt-6-luna"},
            ]
        }
    )
    assert [agent["harness"] for agent in agents] == ["codex"]


def test_a_non_string_model_is_kept_as_unspecified() -> None:
    """A model that is not text stays unset rather than becoming its repr."""
    agents = _configured_agents({"agents": [{"name": "codex", "model_name": 6}]})
    assert agents[0]["model_name"] is None


def test_provider_default_effort_is_not_an_explicit_pin() -> None:
    """Missing kwargs are the provider default, which does not pin effort."""
    agents = _configured_agents(
        {"agents": [{"name": "codex", "model_name": "gpt-6-luna"}]}
    )
    assert agents[0]["model_identity"]["reasoning_effort"] == PROVIDER_DEFAULT
    assert agents[0]["effort_explicit"] is False


def test_an_explicit_effort_is_marked_pinned() -> None:
    """A recognized effort in the agent kwargs is an explicit pin."""
    agents = _configured_agents(
        {
            "agents": [
                {
                    "name": "codex",
                    "model_name": "gpt-6-luna",
                    "kwargs": {"reasoning_effort": "high"},
                }
            ]
        }
    )
    assert agents[0]["model_identity"]["reasoning_effort"] == "high"
    assert agents[0]["effort_explicit"] is True


def test_a_known_model_prefix_is_stripped_when_the_provider_is_absent() -> None:
    """An unscoped name adopts the harness provider and drops its prefix."""
    identity = _model_fields("antigravity-cli", "google/gemini-4-argon", effort="high")
    assert identity["model_name"] == "gemini-4-argon"
    assert identity["model_provider"] == "antigravity"
    assert identity["reasoning_effort"] == "high"


def test_a_canonical_identity_keeps_the_name_it_was_given() -> None:
    """Canonical rows are already resolved, so a prefix is left in place."""
    identity = _model_fields(
        "antigravity-cli",
        "google/gemini-4-argon",
        provider="google",
        effort="high",
        canonical=True,
    )
    assert identity["model_name"] == "google/gemini-4-argon"
    assert identity["model_provider"] == "google"


def test_a_missing_harness_version_still_matches() -> None:
    """An unpinned side matches a pin; two different pins do not."""
    configured = _configured_agents(
        {"agents": [{"name": "codex", "model_name": "gpt-6-luna"}]}
    )[0]
    configured["harness_version"] = "1.2.3"
    observed = {
        "harness": "codex",
        "harness_version": None,
        "model_identity": configured["model_identity"],
    }
    assert _matches_configuration(observed, configured) is True
    observed["harness_version"] = "9.9.9"
    assert _matches_configuration(observed, configured) is False


def test_an_unrecorded_effort_matches_an_explicit_pin() -> None:
    """A trial that stored no effort still belongs to the pinned configuration."""
    configured = _configured_agents(
        {
            "agents": [
                {
                    "name": "codex",
                    "model_name": "gpt-6-luna",
                    "kwargs": {"reasoning_effort": "high"},
                }
            ]
        }
    )[0]
    identity: dict[str, object] = {
        **configured["model_identity"],
        "reasoning_effort": None,
    }
    observed = {
        "harness": "codex",
        "harness_version": None,
        "model_identity": identity,
    }
    assert _matches_configuration(observed, configured) is True
    identity["reasoning_effort"] = "low"
    assert _matches_configuration(observed, configured) is False


def test_a_different_model_on_the_same_harness_does_not_match() -> None:
    """Model name and provider are part of the match, not just the harness."""
    configured = _configured_agents(
        {"agents": [{"name": "codex", "model_name": "gpt-6-luna"}]}
    )[0]
    other_name = {**configured["model_identity"], "model_name": "gpt-6-terra"}
    observed = {
        "harness": "codex",
        "harness_version": None,
        "model_identity": other_name,
    }
    assert _matches_configuration(observed, configured) is False
    other_provider = {**configured["model_identity"], "model_provider": "other"}
    observed["model_identity"] = other_provider
    assert _matches_configuration(observed, configured) is False


def test_a_different_harness_does_not_match() -> None:
    """The harness name is part of the identity, not just the model."""
    configured = _configured_agents(
        {"agents": [{"name": "codex", "model_name": "gpt-6-luna"}]}
    )[0]
    observed = {
        "harness": "claude-code",
        "harness_version": None,
        "model_identity": configured["model_identity"],
    }
    assert _matches_configuration(observed, configured) is False


def test_configuration_keys_keep_a_different_pin_apart() -> None:
    """Two pins of one model are two configurations."""
    bare = _configured_agents(
        {"agents": [{"name": "codex", "model_name": "gpt-6-luna"}]}
    )[0]
    pinned = {**bare, "harness_version": "1.2.3"}
    assert _configuration_key(bare) != _configuration_key(pinned)
    assert _configuration_key(bare)[2] == bare["model_identity"]["model_key"]


def test_a_batch_whose_only_trial_is_hidden_yields_no_choice() -> None:
    """A hidden trial is not a choice, and it leaves no empty job behind."""
    assert _execution_choices(_as_rows([_row(trial_visible=False)])) == []


def test_a_hidden_sibling_does_not_emit_a_fallback_choice() -> None:
    """A hidden trial beside a visible one suppresses unmatched fallback choices."""
    visible = _row(
        status=RunStatus.FAILED,
        job_config={
            "agents": [
                {"name": "codex", "model_name": "gpt-6-luna"},
                {"name": "claude-code", "model_name": "claude-sonnet-4-6"},
            ]
        },
    )
    hidden = _row(
        status=RunStatus.FAILED,
        run_id=visible["run_id"],
        created_at=visible["created_at"],
        job_id=visible["job_id"],
        task_id=visible["task_id"],
        task_org=visible["task_org"],
        task_name=visible["task_name"],
        task_version=visible["task_version"],
        job_task_digest=visible["job_task_digest"],
        trial_visible=False,
        job_config=visible["job_config"],
    )
    choices = _execution_choices(_as_rows([visible, hidden]))
    assert [choice["trial_id"] for choice in choices] == [str(visible["trial_id"])]


def test_a_job_that_is_still_running_yields_no_choice() -> None:
    """Only a succeeded, failed or cancelled job is evidence."""
    assert (
        _execution_choices(_as_rows([_row(status=RunStatus.PENDING, trial_id=None)]))
        == []
    )


def test_a_failed_job_with_no_trial_keeps_its_configured_agent() -> None:
    """A terminal failure with no trial is still a choice, under the job digest."""
    row = _row(status=RunStatus.FAILED, trial_id=None)
    choices = _execution_choices(_as_rows([row]))
    assert len(choices) == 1
    assert choices[0]["trial_id"] is None
    assert choices[0]["task_digest"] == DIGEST
    assert choices[0]["status"] == "failed"
    assert choices[0]["harness"] == "codex"
    assert choices[0]["model"] == "gpt-6-luna"


def test_a_failed_job_with_no_agent_is_an_unspecified_choice() -> None:
    """No configured agent still leaves one choice, named as unspecified."""
    row = _row(status=RunStatus.FAILED, trial_id=None, job_config={"agents": []})
    choices = _execution_choices(_as_rows([row]))
    assert len(choices) == 1
    assert choices[0]["model"] == "Unspecified model"
    assert choices[0]["harness"] == "Unknown"
    assert choices[0]["version"] == "Unknown"


def test_a_visible_trial_is_indexed_under_its_own_digest() -> None:
    """An indexed choice keeps the trial id and the trial's task digest."""
    row = _row()
    choices = _execution_choices(_as_rows([row]))
    assert len(choices) == 1
    assert choices[0]["trial_id"] == str(row["trial_id"])
    assert choices[0]["task_digest"] == TRIAL_DIGEST
    assert choices[0]["run_id"] == str(row["run_id"])
    assert choices[0]["job_id"] == str(row["job_id"])
    assert choices[0]["status"] == "succeeded"


def test_a_matched_trial_does_not_also_emit_that_configuration() -> None:
    """A configuration the trial already matched is not repeated as unmatched."""
    row = _row(
        status=RunStatus.FAILED,
        job_config={
            "agents": [
                {"name": "codex", "model_name": "gpt-6-luna"},
                {"name": "claude-code", "model_name": "claude-sonnet-4-6"},
            ]
        },
    )
    choices = _execution_choices(_as_rows([row]))
    indexed = [choice for choice in choices if choice["trial_id"] is not None]
    unmatched = [choice for choice in choices if choice["trial_id"] is None]
    assert len(indexed) == 1
    assert [choice["harness"] for choice in unmatched] == ["claude-code"]


def test_one_matching_configuration_lends_its_effort_when_the_trial_has_none() -> None:
    """A single match fills in the effort the trial did not record."""
    row = _row(
        job_config={
            "agents": [
                {
                    "name": "codex",
                    "model_name": "gpt-6-luna",
                    "kwargs": {"reasoning_effort": "high"},
                }
            ]
        },
        evaluation_config={"harness": "codex", "model_name": "gpt-6-luna"},
    )
    choices = _execution_choices(_as_rows([row]))
    assert choices[0]["reasoning_effort"] == "high"


def test_two_matching_configurations_do_not_lend_an_effort() -> None:
    """Two matches are ambiguous, so a trial with no effort stays without one."""
    high = {
        "name": "codex",
        "model_name": "gpt-6-luna",
        "kwargs": {"reasoning_effort": "high"},
    }
    low = {**high, "kwargs": {"reasoning_effort": "low"}}
    row = _row(
        job_config={"agents": [high, low]},
        evaluation_config={"harness": "codex", "model_name": "gpt-6-luna"},
    )
    choices = _execution_choices(_as_rows([row]))
    assert choices[0]["reasoning_effort"] is None


def test_too_many_configured_agents_are_refused() -> None:
    """One job cannot name more agents than the leaderboard will read."""
    agents = [
        {"name": "codex", "model_name": f"model-{index}"}
        for index in range(MAX_READ_ROWS + 1)
    ]
    with pytest.raises(LeaderboardCapacityExceeded):
        _configured_agents({"agents": agents})


def test_too_many_match_cells_are_refused() -> None:
    """Trials times configurations cannot exceed the aggregation budget."""
    agents = [{"name": "codex", "model_name": "gpt-6-luna"} for _ in range(1000)]
    width = MAX_AGGREGATION_CELLS // 1000 + 1
    rows = [_row(job_config={"agents": agents}, trial_id=uuid4()) for _ in range(width)]
    # One job has one task. groupby keeps one batch when the run and job match.
    for row in rows[1:]:
        for key in (
            "run_id",
            "created_at",
            "job_id",
            "status",
            "task_id",
            "task_org",
            "task_name",
            "task_version",
            "job_task_digest",
            "job_config",
        ):
            row[key] = rows[0][key]
    with pytest.raises(LeaderboardCapacityExceeded):
        _execution_choices(_as_rows(rows))


def test_an_indexed_choice_uses_the_trials_digest_and_status() -> None:
    """The choice helper does not borrow a job digest for an indexed trial."""
    row = _row(status=RunStatus.CANCELLED)
    choice = _execution_choice(
        cast(RowMapping, row),
        {
            "harness": "codex",
            "model_name": "gpt-6-luna",
            "model_identity": _model_fields("codex", "gpt-6-luna"),
        },
        indexed=True,
    )
    assert choice["task_digest"] == TRIAL_DIGEST
    assert choice["status"] == "cancelled"
    unindexed = _execution_choice(cast(RowMapping, row), {}, indexed=False)
    assert unindexed["task_digest"] == DIGEST
    assert unindexed["trial_id"] is None
    assert unindexed["model"] == "Unspecified model"


async def test_load_standard_catalog_replaces_unreadable_alias_via_shared_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog reuses _visible_aliases: unreadable ids map, readable ids stay put."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices
    from ge_core.ports.identity import Principal, Role

    saved_unreadable, visible_replacement, saved_readable = uuid4(), uuid4(), uuid4()
    g_id = uuid4()
    stored = [
        {
            "group_id": str(g_id),
            "name": "Aliased",
            "legacy": False,
            "task_ids": [str(saved_unreadable), str(saved_readable)],
            "task_families": {
                str(saved_unreadable): ["acme", "alpha"],
                str(saved_readable): ["acme", "beta"],
            },
            "task_version_from": 1,
            "task_version_to": 1,
            "run_group_ids": None,
            "harness_versions": {"codex": ["1.0"]},
            "harness_models": {},
        }
    ]
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id="owner-1",
        visibility="private",
        published_at=None,
        archived_at=None,
        deletion_started_at=None,
    )
    visible_alpha = SimpleNamespace(
        task_id=visible_replacement, org="acme", name="alpha"
    )
    saved_alpha = SimpleNamespace(task_id=saved_unreadable, org="acme", name="alpha")
    saved_beta = SimpleNamespace(task_id=saved_readable, org="acme", name="beta")
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_owner",
        lambda _b: SimpleNamespace(definitions=AsyncMock(return_value=stored)),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "visible_benchmark_group_tasks",
        AsyncMock(return_value=[visible_alpha, saved_beta]),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "fetch_rows",
        AsyncMock(return_value=[(saved_alpha, False), (saved_beta, True)]),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_member_families",
        AsyncMock(return_value=frozenset({("acme", "alpha"), ("acme", "beta")})),
    )
    catalog = await task_qa_choices._load_standard_catalog(
        AsyncMock(), Principal(user_id="admin-1", role=Role.ADMIN), benchmark
    )
    aliased_group, allowed = catalog.standard[str(g_id)]
    assert aliased_group.task_ids == [visible_replacement, saved_readable]
    assert allowed == {
        ("acme", "alpha"): str(visible_replacement),
        ("acme", "beta"): str(saved_readable),
    }


async def test_load_standard_catalog_preserves_persisted_unavailable_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored group with unavailable=True stays unavailable even if tasks exist."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices
    from ge_core.ports.identity import Principal, Role

    task_id, g_id = uuid4(), uuid4()
    stored = [
        {
            "group_id": str(g_id),
            "name": "Persisted Unavailable",
            "legacy": False,
            "unavailable": True,
            "task_ids": [str(task_id)],
            "task_families": {str(task_id): ["acme", "alpha"]},
            "task_version_from": 1,
            "task_version_to": 1,
            "run_group_ids": None,
            "harness_versions": {"codex": ["1.0"]},
            "harness_models": {},
        }
    ]
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id="owner-1",
        visibility="private",
        published_at=None,
        archived_at=None,
        deletion_started_at=None,
    )
    task_obj = SimpleNamespace(task_id=task_id, org="acme", name="alpha")
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_owner",
        lambda _b: SimpleNamespace(definitions=AsyncMock(return_value=stored)),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "visible_benchmark_group_tasks",
        AsyncMock(return_value=[task_obj]),
    )
    monkeypatch.setattr(
        task_qa_choices, "fetch_rows", AsyncMock(return_value=[(task_obj, True)])
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_member_families",
        AsyncMock(return_value=frozenset({("acme", "alpha")})),
    )
    catalog = await task_qa_choices._load_standard_catalog(
        AsyncMock(), Principal(user_id="owner-1", role=Role.CONTRIBUTOR), benchmark
    )
    assert catalog.meta == [
        {"id": str(g_id), "name": "Persisted Unavailable", "unavailable": True}
    ]
    assert str(g_id) not in catalog.standard


async def test_load_standard_catalog_checks_pinned_runs_and_skips_unused_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing pinned runs mark a group unavailable; absent legacy skips settings."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices
    from ge_core.ports.identity import Principal, Role

    task_id, visible_run, hidden_run = uuid4(), uuid4(), uuid4()
    g_ok, g_hidden = uuid4(), uuid4()
    stored = [
        {
            "group_id": str(g_ok),
            "name": "Visible Run",
            "legacy": False,
            "task_ids": [str(task_id)],
            "task_families": {str(task_id): ["acme", "alpha"]},
            "task_version_from": 1,
            "task_version_to": 1,
            "run_group_ids": [str(visible_run)],
            "harness_versions": {"codex": ["1.0"]},
            "harness_models": {},
        },
        {
            "group_id": str(g_hidden),
            "name": "Hidden Run",
            "legacy": False,
            "task_ids": [str(task_id)],
            "task_families": {str(task_id): ["acme", "alpha"]},
            "task_version_from": 1,
            "task_version_to": 1,
            "run_group_ids": [str(hidden_run)],
            "harness_versions": {"codex": ["1.0"]},
            "harness_models": {},
        },
    ]
    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id="owner-1",
        visibility="private",
        published_at=None,
        archived_at=None,
        deletion_started_at=None,
    )
    principal = Principal(user_id="admin-1", role=Role.ADMIN)
    task_obj = SimpleNamespace(task_id=task_id, org="acme", name="alpha")
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_owner",
        lambda _b: SimpleNamespace(definitions=AsyncMock(return_value=stored)),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "visible_benchmark_group_tasks",
        AsyncMock(return_value=[task_obj]),
    )
    monkeypatch.setattr(
        task_qa_choices, "fetch_rows", AsyncMock(return_value=[(task_obj, True)])
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_member_families",
        AsyncMock(return_value=frozenset({("acme", "alpha")})),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "read_settings",
        AsyncMock(side_effect=AssertionError("No legacy group; skip read_settings")),
    )
    db = AsyncMock()
    db.scalars.return_value = [visible_run]
    catalog = await task_qa_choices._load_standard_catalog(db, principal, benchmark)
    assert catalog.meta == [
        {"id": str(g_ok), "name": "Visible Run", "unavailable": False},
        {"id": str(g_hidden), "name": "Hidden Run", "unavailable": True},
    ]
    assert set(catalog.standard) == {str(g_ok)}
    assert catalog.legacy is None


async def test_load_standard_catalog_marks_legacy_source_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An untouched benchmark's legacy group reflects read_settings source status."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices
    from ge_core.ports.identity import Principal, Role

    benchmark = SimpleNamespace(
        benchmark_id=uuid4(),
        owner_id="owner-1",
        visibility="private",
        published_at=None,
        archived_at=None,
        deletion_started_at=None,
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_owner",
        lambda _b: SimpleNamespace(definitions=AsyncMock(return_value=[])),
    )
    monkeypatch.setattr(
        task_qa_choices, "visible_benchmark_group_tasks", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        task_qa_choices,
        "benchmark_member_families",
        AsyncMock(return_value=frozenset()),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "read_settings",
        AsyncMock(return_value=SimpleNamespace(source_unavailable=True)),
    )
    catalog = await task_qa_choices._load_standard_catalog(
        AsyncMock(), Principal(user_id="owner-1", role=Role.CONTRIBUTOR), benchmark
    )
    assert len(catalog.meta) == 1
    assert catalog.meta[0]["unavailable"] is True
    assert catalog.legacy_id is None


async def test_load_model_catalog_handles_unsaved_unavailable_and_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Model catalog returns None when unsaved, unavailable on error, or parts."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices
    from ge_api.services.custom_benchmark_leaderboard import BenchmarkRevisionNotFound
    from ge_core.ports.identity import Principal, Role

    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id="owner-1")
    principal = Principal(user_id="owner-1", role=Role.CONTRIBUTOR)

    monkeypatch.setattr(
        task_qa_choices, "default_audience", AsyncMock(return_value=None)
    )
    assert (
        await task_qa_choices._load_model_catalog(AsyncMock(), principal, benchmark)
        is None
    )

    group = _group()
    monkeypatch.setattr(
        task_qa_choices, "default_audience", AsyncMock(return_value="custom")
    )
    monkeypatch.setattr(
        task_qa_choices,
        "model_group_context",
        AsyncMock(return_value=SimpleNamespace(groups=[group])),
    )
    monkeypatch.setattr(
        task_qa_choices,
        "setup_families",
        lambda _ctx: (_ for _ in ()).throw(BenchmarkRevisionNotFound("missing")),
    )
    unavailable = await task_qa_choices._load_model_catalog(
        AsyncMock(), principal, benchmark
    )
    assert unavailable is not None
    assert unavailable.meta == {
        "id": "models",
        "name": "Model groups",
        "unavailable": True,
    }

    monkeypatch.setattr(
        task_qa_choices,
        "setup_families",
        lambda _ctx: {("acme", "widget"): str(uuid4())},
    )
    available = await task_qa_choices._load_model_catalog(
        AsyncMock(), principal, benchmark
    )
    assert available is not None
    assert available.meta == {
        "id": "models",
        "name": "Model groups",
        "unavailable": False,
        "parts": [{"id": str(group.group_id), "name": "Luna"}],
    }


async def test_iter_run_batches_streams_keyset_pages_preserving_order_and_packing() -> (
    None
):
    """_iter_run_batches keyset-pages runs and preserves cross-page batch packing."""
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.services.task_qa_choices import _iter_run_batches
    from ge_core.ports.identity import Principal, Role

    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    r1, r4, r5 = uuid4(), uuid4(), uuid4()
    r2, r3 = sorted((uuid4(), uuid4()))
    # Page 1 ends with r2 (400), page 2 starts with r3 (500): [r2, r3] pack together.
    pages = [
        [(r1, t0 + timedelta(hours=4), 2200), (r2, t0 + timedelta(hours=3), 400)],
        [(r3, t0 + timedelta(hours=3), 500), (r4, t0 + timedelta(hours=2), 5000)],
        [(r5, t0 + timedelta(hours=1), 100)],
    ]
    seen_sql: list[str] = []
    seen_params: list[set[object]] = []

    async def fake_execute(stmt):
        """Capture compiled SQL + bind values and serve the next synthetic page."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        seen_sql.append(str(compiled))
        seen_params.append(set(compiled.params.values()))
        return SimpleNamespace(all=lambda: pages.pop(0))

    db = AsyncMock()
    db.execute.side_effect = fake_execute
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id="owner-1")
    principal = Principal(user_id="owner-1", role=Role.CONTRIBUTOR)

    streamed = [
        batch
        async for batch in _iter_run_batches(
            db,
            principal,
            benchmark,
            None,
            page_runs=2,
            max_runs=2,
            target_trials=2500,
        )
    ]
    assert streamed == [[r1], [r2, r3], [r4], [r5]]
    assert len(seen_sql) == 3
    for sql in seen_sql:
        assert "ORDER BY run_groups.created_at DESC, run_groups.group_id ASC" in sql
        assert "LIMIT" in sql
    assert "run_groups.created_at <" not in seen_sql[0]
    assert "run_groups.created_at <" in seen_sql[1]
    assert "run_groups.group_id >" in seen_sql[1]
    assert {t0 + timedelta(hours=3), r2} <= seen_params[1]
    assert r1 not in seen_params[1]
    assert "run_groups.created_at <" in seen_sql[2]
    assert {t0 + timedelta(hours=2), r4} <= seen_params[2]
    assert r3 not in seen_params[2]

    # Exact-size final page followed by an empty page still flushes the open batch.
    exact_pages = [
        [(r1, t0 + timedelta(hours=2), 100), (r2, t0 + timedelta(hours=1), 100)],
        [],
    ]
    exact_db = AsyncMock()
    exact_db.execute.side_effect = lambda _stmt: SimpleNamespace(
        all=lambda: exact_pages.pop(0)
    )
    exact_streamed = [
        batch
        async for batch in _iter_run_batches(
            exact_db, principal, benchmark, None, page_runs=2, max_runs=5
        )
    ]
    assert exact_streamed == [[r1, r2]]

    # Unpinned query returning zero rows yields nothing after one DB page.
    empty_unpinned_db = AsyncMock()
    empty_unpinned_db.execute.return_value = SimpleNamespace(all=lambda: [])
    empty_unpinned = [
        batch
        async for batch in _iter_run_batches(
            empty_unpinned_db, principal, benchmark, None
        )
    ]
    assert empty_unpinned == []
    assert empty_unpinned_db.execute.await_count == 1

    # Empty pinned_run_ids yields nothing without touching the database.
    empty_db = AsyncMock()
    empty_batches = [
        batch async for batch in _iter_run_batches(empty_db, principal, benchmark, [])
    ]
    assert empty_batches == []
    empty_db.execute.assert_not_awaited()


async def test_iter_batch_records_keeps_split_job_complete_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keyset paging carries trailing job rows so hidden_trials is never split."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices

    run_id = uuid4()
    job1, job2, job3 = uuid4(), uuid4(), uuid4()
    ts = datetime(2026, 12, 1, tzinfo=UTC)
    visible_job2 = _row(
        run_id=run_id,
        created_at=ts,
        job_id=job2,
        status=RunStatus.FAILED,
        job_config={
            "agents": [
                {"name": "codex", "model_name": "gpt-6-luna"},
                {"name": "claude-code", "model_name": "claude-sonnet-4-6"},
            ]
        },
    )
    hidden_job2 = {
        **visible_job2,
        "trial_id": uuid4(),
        "trial_visible": False,
    }
    pages = [
        _as_rows(
            [
                _row(run_id=run_id, created_at=ts, job_id=job1),
                visible_job2,
            ]
        ),
        _as_rows(
            [
                hidden_job2,
                # Review (PR 4337, r5014992516): SUCCEEDED + trial_id=None has
                # observed=[], so _execution_choices emits a choice (:579-584).
                _row(run_id=run_id, created_at=ts, job_id=job3, trial_id=None),
            ]
        ),
        [],
    ]
    seen_cursors: list[object] = []

    async def fake_page(_db, _principal, _benchmark, _batch, cursor, *, page_rows):
        """Return synthetic keyset pages and record each cursor advance."""
        assert page_rows == 2
        seen_cursors.append(cursor)
        return pages.pop(0)

    monkeypatch.setattr(task_qa_choices, "_load_execution_page", fake_page)
    yielded_choices = []
    async for chunk in task_qa_choices._iter_batch_records(
        AsyncMock(),
        SimpleNamespace(),
        SimpleNamespace(),
        [run_id],
        page_rows=2,
    ):
        yielded_choices.extend(
            task_qa_choices._execution_choices(chunk, enforce_budget=False)
        )
    job2_choices = [c for c in yielded_choices if c["job_id"] == str(job2)]
    assert [c["trial_id"] for c in job2_choices] == [str(visible_job2["trial_id"])]
    assert len(yielded_choices) == 3
    assert seen_cursors[0] is None
    assert seen_cursors[1] == (ts, run_id, job2, visible_job2["trial_id"])
    assert seen_cursors[2] == (ts, run_id, job3, None)


async def test_iter_batch_records_carries_giant_job_across_three_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One giant job spanning three pages keeps its page-3 hidden trial suppression."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import task_qa_choices

    run_id = uuid4()
    giant_job, boundary_null_job, after_job = uuid4(), uuid4(), uuid4()
    ts = datetime(2026, 12, 1, tzinfo=UTC)
    base_giant = _row(
        run_id=run_id,
        created_at=ts,
        job_id=giant_job,
        status=RunStatus.FAILED,
        job_config={
            "agents": [
                {"name": "codex", "model_name": "gpt-6-luna"},
                {"name": "claude-code", "model_name": "claude-sonnet-4-6"},
            ]
        },
    )
    visible_trials = [{**base_giant, "trial_id": uuid4()} for _ in range(4)]
    hidden_last = {**base_giant, "trial_id": uuid4(), "trial_visible": False}
    null_boundary = _row(
        run_id=run_id,
        created_at=ts,
        job_id=boundary_null_job,
        status=RunStatus.FAILED,
        trial_id=None,
    )
    trailing = _row(run_id=run_id, created_at=ts, job_id=after_job)
    pages = [
        _as_rows(visible_trials[:2]),
        _as_rows(visible_trials[2:4]),
        _as_rows([hidden_last, null_boundary]),
        _as_rows([trailing]),
    ]
    seen_cursors: list[object] = []

    async def fake_page(_db, _principal, _benchmark, _batch, cursor, *, page_rows):
        """Serve synthetic 2-row pages across one 5-trial giant job and a null job."""
        assert page_rows == 2
        seen_cursors.append(cursor)
        return pages.pop(0)

    monkeypatch.setattr(task_qa_choices, "_load_execution_page", fake_page)
    chunks: list[list[RowMapping]] = []
    choices: list[dict[str, object]] = []
    async for chunk in task_qa_choices._iter_batch_records(
        AsyncMock(),
        SimpleNamespace(),
        SimpleNamespace(),
        [run_id],
        page_rows=2,
    ):
        chunks.append(chunk)
        choices.extend(task_qa_choices._execution_choices(chunk, enforce_budget=False))
    giant_choices = [c for c in choices if c["job_id"] == str(giant_job)]
    assert [c["trial_id"] for c in giant_choices] == [
        str(t["trial_id"]) for t in visible_trials
    ]
    assert len(chunks) == 2
    assert len(chunks[0]) == 5
    assert [c["job_id"] for c in choices if c["job_id"] != str(giant_job)] == [
        str(boundary_null_job),
        str(after_job),
    ]
    assert seen_cursors[3] == (ts, run_id, boundary_null_job, None)


def test_execution_cursor_clause_handles_null_and_present_trial_ids() -> None:
    """Keyset predicates advance past trial-less jobs and within multi-trial jobs."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services.task_qa_choices import _execution_cursor_clause

    ts = datetime(2026, 12, 1, tzinfo=UTC)
    run_id, job_id, trial_id = uuid4(), uuid4(), uuid4()
    null_sql = str(
        _execution_cursor_clause((ts, run_id, job_id, None)).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "trials.trial_id >" not in null_sql
    assert "job_submissions.job_id >" in null_sql

    trial_sql = str(
        _execution_cursor_clause((ts, run_id, job_id, trial_id)).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "trials.trial_id >" in trial_sql
    assert "job_submissions.job_id >" in trial_sql


async def test_load_execution_page_uses_materialized_visible_trials_membership() -> (
    None
):
    """_load_execution_page uses materialized visible_trials IN ... IS TRUE."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.services.task_qa_choices import _load_execution_page
    from ge_core.ports.identity import Principal, Role

    captured: list[str] = []

    async def fake_execute(stmt):
        """Capture compiled PostgreSQL SQL and return an empty result."""
        captured.append(str(stmt.compile(dialect=postgresql.dialect())))
        return SimpleNamespace(all=lambda: [])

    db = AsyncMock()
    db.execute.side_effect = fake_execute
    benchmark = SimpleNamespace(benchmark_id=uuid4(), owner_id="owner-1")
    for principal in (
        Principal(user_id="admin-1", role=Role.ADMIN),
        Principal(user_id="owner-1", role=Role.CONTRIBUTOR),
    ):
        await _load_execution_page(db, principal, benchmark, [uuid4()], None)

    assert len(captured) == 2
    for sql in captured:
        assert "execution_page AS MATERIALIZED" in sql
        assert "visible_trials AS MATERIALIZED" in sql
        assert "execution_page.trial_id IN (SELECT visible_trials.trial_id" in sql
        assert "IS true AS trial_visible" in sql
        assert "LEFT OUTER JOIN visible_trials" not in sql


def test_narrowed_projection_matches_full_config_and_skips_read_budget_caps() -> None:
    """Narrowed JSONB rows match legacy choices and honor enforce_budget=False."""
    full = _row(
        status=RunStatus.FAILED,
        job_config={
            "agents": [
                {"name": "codex", "model_name": "gpt-6-luna"},
                {"name": "claude-code", "model_name": "claude-sonnet-4-6"},
            ],
            "extra_unused_payload": "x" * 1000,
        },
        evaluation_config={
            "harness": "codex",
            "harness_version": "1.2.3",
            "model_name": "gpt-6-luna",
            "model_provider": "openai",
            "reasoning_effort": "high",
            "extra_unused_eval": "y" * 1000,
        },
    )
    narrow = {
        key: value
        for key, value in full.items()
        if key not in {"job_config", "evaluation_config"}
    }
    narrow.update(
        {
            "job_agents": full["job_config"]["agents"],
            "eval_harness": "codex",
            "eval_harness_version": "1.2.3",
            "eval_model_name": "gpt-6-luna",
            "eval_model_provider": "openai",
            "eval_reasoning_effort": "high",
        }
    )
    assert _execution_choices(_as_rows([narrow]), enforce_budget=False) == (
        _execution_choices(_as_rows([full]), enforce_budget=True)
    )
    malformed = {**narrow, "trial_id": None, "job_agents": "not-a-list"}
    malformed_choices = _execution_choices(_as_rows([malformed]), enforce_budget=False)
    assert len(malformed_choices) == 1
    assert malformed_choices[0]["model"] == "Unspecified model"
    # Giant agent list exceeds MAX_READ_ROWS under legacy budget, passes uncapped.
    giant_agents = [
        {"name": "codex", "model_name": f"model-{index}"}
        for index in range(MAX_READ_ROWS + 1)
    ]
    assert (
        len(_configured_agents({"agents": giant_agents}, enforce_budget=False))
        == MAX_READ_ROWS + 1
    )


def test_selection_accumulator_cascades_pages_selected_run_stale_and_digest() -> None:
    """Accumulator matches filterExecutions, 50-run paging, stale run and digests."""
    from ge_api.services.task_qa_choices import (
        EVIDENCE_RUN_PAGE_SIZE,
        _SelectionAccumulator,
    )
    from ge_api.task_qa_schemas import QaEvidenceFilter

    task_a, task_b = str(uuid4()), str(uuid4())
    model_a = _model_fields("codex", "gpt-6-luna", provider="openai", effort="high")
    model_b = _model_fields(
        "claude-code", "claude-sonnet-4-6", provider="anthropic", effort="low"
    )
    runs = [str(uuid4()) for _ in range(EVIDENCE_RUN_PAGE_SIZE + 5)]

    def make_choice(run_id: str, task_id: str, harness: str, version: str, ident):
        """Construct one normalized choice dict for accumulator tests."""
        return {
            "run_id": run_id,
            "created_at": "2026-12-01T00:00:00+00:00",
            "job_id": str(uuid4()),
            "task_id": task_id,
            "task_org": "acme",
            "task_name": "t1" if task_id == task_a else "t2",
            "task_version": 1,
            "task_digest": DIGEST,
            "trial_id": str(uuid4()),
            "model": ident["model_name"],
            **ident,
            "harness": harness,
            "version": version,
            "status": "succeeded",
        }

    # 1. Cascade + paging + selected_run outside page 1 vs on page 2.
    target_run = runs[EVIDENCE_RUN_PAGE_SIZE + 2]
    all_choices = [
        item
        for rid in runs
        for item in (
            make_choice(rid, task_a, "codex", "1.0", model_a),
            make_choice(rid, task_b, "claude-code", "2.0", model_b),
        )
    ]
    filt = QaEvidenceFilter(
        comparison_id="all",
        model_keys=[model_a["model_key"]],
        harness="codex",
        run_id=target_run,
    )
    acc = _SelectionAccumulator(filt, run_offset=0)
    for item in all_choices:
        acc.add(item)
    built = acc.build()
    assert len(built["models"]) == 2
    assert len(built["tasks"]) == 2
    assert built["harnesses"] == ["codex"]
    assert built["versions"] == ["1.0"]
    assert built["runs_total"] == EVIDENCE_RUN_PAGE_SIZE + 5
    assert len(built["runs"]) == EVIDENCE_RUN_PAGE_SIZE
    assert built["runs_next_offset"] == EVIDENCE_RUN_PAGE_SIZE
    assert built["selected_run"] is not None
    assert built["selected_run"]["run_id"] == target_run
    assert built["selected_run"]["index"] == EVIDENCE_RUN_PAGE_SIZE + 3
    assert built["run_count"] == 1
    assert built["oversized"] is False
    assert built["selection"] is not None
    assert built["selection"]["group_ids"] == [target_run]

    page2_acc = _SelectionAccumulator(filt, run_offset=EVIDENCE_RUN_PAGE_SIZE)
    for item in all_choices:
        page2_acc.add(item)
    page2 = page2_acc.build()
    assert len(page2["runs"]) == 5
    assert page2["runs_next_offset"] is None
    assert page2["selected_run"] is None
    assert page2["selection_digest"] == built["selection_digest"]

    # 2. Stale run_id leaves run_count=0 and selection=None while preserving facets.
    stale_acc = _SelectionAccumulator(
        QaEvidenceFilter(comparison_id="all", harness="codex", run_id=str(uuid4()))
    )
    for item in all_choices:
        stale_acc.add(item)
    stale = stale_acc.build()
    assert stale["run_count"] == 0
    assert stale["selected_run"] is None
    assert stale["selection"] is None
    assert stale["runs_total"] == EVIDENCE_RUN_PAGE_SIZE + 5
    assert stale["harnesses"] == ["codex", "claude-code"]
    assert stale["selection_digest"] != built["selection_digest"]

    # 3. Explicit empty arrays match nothing while keeping base facets intact.
    empty_acc = _SelectionAccumulator(
        QaEvidenceFilter(comparison_id="all", model_keys=[], task_ids=[])
    )
    empty_acc.add(all_choices[0])
    empty_built = empty_acc.build()
    assert len(empty_built["models"]) == 1
    assert len(empty_built["tasks"]) == 1
    assert empty_built["harnesses"] == []
    assert empty_built["run_count"] == 0
    assert empty_built["selection"] is None
    assert empty_built["selection_digest"] is not None

    # 4. Oversized (>max_selected_runs) omits selection, keeps stable digest & drift.
    four = [make_choice(rid, task_a, "codex", "1.0", model_a) for rid in runs[:4]]
    big_acc = _SelectionAccumulator(
        QaEvidenceFilter(comparison_id="all"), max_selected_runs=3
    )
    facets_only_acc = _SelectionAccumulator(
        QaEvidenceFilter(comparison_id="all"),
        include_selection=False,
        max_selected_runs=10,
    )
    for item in four:
        big_acc.add(item)
        facets_only_acc.add(item)
    big_built = big_acc.build()
    assert big_built["oversized"] is True
    assert big_built["run_count"] == 4
    assert big_built["selection"] is None
    assert big_built["selection_digest"] == facets_only_acc.build()["selection_digest"]
    drift_acc = _SelectionAccumulator(
        QaEvidenceFilter(comparison_id="all"), max_selected_runs=3
    )
    for item in four[:3]:
        drift_acc.add(item)
    assert drift_acc.build()["selection_digest"] != big_built["selection_digest"]

    # 5. Model groups parts mode: models is empty, parts filters by part_ids.
    parts_acc = _SelectionAccumulator(
        QaEvidenceFilter(comparison_id="models", model_keys=["p2"]),
        parts=[{"id": "p1", "name": "Part 1"}, {"id": "p2", "name": "Part 2"}],
    )
    parts_acc.add(
        make_choice(runs[0], task_a, "codex", "1.0", model_a), part_ids={"p1"}
    )
    parts_acc.add(
        make_choice(runs[1], task_b, "claude-code", "2.0", model_b),
        part_ids={"p1", "p2"},
    )
    parts_built = parts_acc.build()
    assert parts_built["models"] == []
    assert parts_built["parts"] == [
        {"id": "p1", "name": "Part 1"},
        {"id": "p2", "name": "Part 2"},
    ]
    assert len(parts_built["tasks"]) == 2
    assert parts_built["harnesses"] == ["claude-code"]
    assert parts_built["run_count"] == 1
    assert parts_built["selection"]["group_ids"] == [runs[1]]
