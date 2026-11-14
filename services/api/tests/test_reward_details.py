"""RewardKit criterion evidence is normalized without changing Harbor rewards."""

from __future__ import annotations

import json
import shutil
from importlib.util import find_spec
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa

import ge_api.db.tables as db_tables
from ge_api.db.tables import Base, GtGrade, Trial, TrialReward
from ge_api.services import results
from ge_api.services import retained_agent_metadata as retained_readers
from ge_api.services.results import (
    _read_trial_results,
    _TrialCandidate,
    ingest_trial_result,
)
from ge_api.testing import as_user
from ge_core.harbor.evidence import FilesystemEvidence
from ge_core.models.trial import RewardStatus
from ge_core.scrubber import Scrubber

TRIAL_ID = UUID("22222222-3333-4444-8555-666666666666")


def _criterion_table():
    return db_tables.TrialCriterionResult


def _parse_reward_details(document, *, scrub):
    from ge_core.harbor.reward_details import parse_reward_details

    return parse_reward_details(document, scrub=scrub)


def _details(
    *, criterion_id: str = "ver_alpha", reasoning: str = "kept"
) -> dict[str, object]:
    """The object shape emitted by pinned harbor-rewardkit 0.1.7."""
    return {
        "mean_score": {
            "score": 0.5,
            "criteria": [
                {
                    "id": criterion_id,
                    "name": "states_alpha",
                    "value": 1,
                    "raw": "yes",
                    "weight": 2,
                    "description": "States alpha",
                    "reasoning": reasoning,
                },
                {
                    "id": "ver_beta",
                    "name": "states_beta",
                    "value": 0,
                    "raw": "no",
                    "weight": 1,
                    "description": "States beta",
                    "reasoning": "the answer never mentioned beta",
                },
                {
                    "id": "ver_timeout",
                    "name": "states_gamma",
                    "value": 0,
                    "weight": 1,
                    "description": "States gamma",
                    "error": "LLM judge timed out after 900 seconds",
                },
            ],
            "kind": "agent",
            "judge": {"agent": "codex", "model": "gpt-5.4-mini"},
        }
    }


def _trial_payload(
    *, reward: float | None = 0.5, exception_type: str | None = None
) -> dict[str, object]:
    return {
        "id": str(TRIAL_ID),
        "task_name": "acme/widget",
        "trial_name": "widget__criteria",
        "agent_info": {"name": "codex", "version": "1"},
        "verifier_result": (
            {"rewards": {"mean_score": reward, "reward": reward}}
            if reward is not None
            else None
        ),
        "exception_info": (
            {"exception_type": exception_type} if exception_type else None
        ),
    }


def _write_terminal_trial(
    root: Path,
    payload: dict[str, object],
    *,
    details: dict[str, object] | None,
) -> None:
    trial_dir = root / str(payload["trial_name"])
    verifier_dir = trial_dir / "verifier"
    verifier_dir.mkdir(parents=True, exist_ok=True)
    (trial_dir / "result.json").write_text(json.dumps(payload), encoding="utf-8")
    (trial_dir / "lock.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "task": {
                    "name": "widget",
                    "type": "local",
                    "digest": "sha256:" + "e" * 64,
                },
            }
        ),
        encoding="utf-8",
    )
    details_path = verifier_dir / "reward-details.json"
    if details is None:
        details_path.unlink(missing_ok=True)
    else:
        details_path.write_text(json.dumps(details), encoding="utf-8")


def _terminal_candidate(root: Path) -> _TrialCandidate:
    [candidate] = _read_trial_results(root).candidates
    assert isinstance(candidate.result, dict)
    return candidate


def test_trial_reader_limits_results_to_named_directories(tmp_path: Path) -> None:
    first = _trial_payload()
    first["id"] = "11111111-1111-4111-8111-111111111111"
    first["trial_name"] = "z-trial"
    second = _trial_payload()
    second["id"] = "33333333-3333-4333-8333-333333333333"
    second["trial_name"] = "a-trial"
    excluded = _trial_payload()
    excluded["id"] = "44444444-4444-4444-8444-444444444444"
    excluded["trial_name"] = "excluded-trial"
    for payload in (first, second, excluded):
        _write_terminal_trial(tmp_path, payload, details={})

    batch = _read_trial_results(
        tmp_path,
        included_directories=frozenset({"z-trial", "a-trial", "missing-trial"}),
    )

    assert [candidate.result["trial_name"] for candidate in batch.candidates] == [
        "a-trial",
        "z-trial",
    ]
    assert batch.unreadable == 1


def test_trial_reader_wires_typed_trajectory_calls_into_evidence(
    tmp_path: Path,
) -> None:
    payload = _trial_payload(reward=1.0)
    payload["agent_result"] = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
    }
    payload["agent_execution"] = {
        "started_at": "2026-09-03T17:32:58Z",
        "finished_at": "2026-09-03T17:33:38Z",
    }
    _write_terminal_trial(tmp_path, payload, details={})
    trajectory = tmp_path / str(payload["trial_name"]) / "agent/trajectory.json"
    trajectory.parent.mkdir()
    trajectory.write_text(
        json.dumps({"steps": [{"source": "agent", "model_name": "openai/gpt-oss"}]})
    )

    candidate = _terminal_candidate(tmp_path)

    assert candidate.evidence.agent_model_calls == 1
    assert candidate.evidence.agent_model_calls_trusted is False


def test_batch_trial_reader_uses_source_agent_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grader = tmp_path / "grader"
    payload = _trial_payload(reward=1.0)
    _write_terminal_trial(grader, payload, details={})
    source = tmp_path / "source-agent-trial"
    trajectory = source / "agent/trajectory.json"
    trajectory.parent.mkdir(parents=True)
    trajectory.write_text(
        json.dumps({"steps": [{"source": "agent", "model_name": "openai/gpt-oss"}]})
    )
    agent_record = {
        "agent_result": {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        },
        "agent_execution": {"finished_at": "2026-09-03T17:33:38Z"},
    }
    monkeypatch.setattr(results, "batch_job_dir", lambda _: tmp_path)
    monkeypatch.setattr(results, "agent_phase_window", lambda _: None)
    monkeypatch.setattr(results, "agent_phase_result", lambda _: agent_record)
    monkeypatch.setattr(results, "agent_phase_trial_dir", lambda _: source)
    monkeypatch.setattr(
        results,
        "inspect_batch_runs",
        lambda *args, **kwargs: {
            TRIAL_ID: FilesystemEvidence("batch_attested", None, True)
        },
    )

    candidate = _terminal_candidate(grader)

    assert candidate.evidence.agent_record == agent_record
    assert candidate.evidence.agent_model_calls == 1
    assert candidate.evidence.agent_model_calls_trusted is True


async def _ingest_candidate(session, candidate: _TrialCandidate) -> None:
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(session, candidate.result, _evidence=candidate.evidence)


def test_trial_criterion_results_table_is_registered() -> None:
    assert "trial_criterion_results" in Base.metadata.tables


async def test_trial_criterion_results_fk_uses_base_convention(session) -> None:
    constraint_name = await session.scalar(
        sa.text(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'trial_criterion_results'::regclass "
            "AND contype = 'f'"
        )
    )

    assert constraint_name == "fk_trial_criterion_results_trial_id"


def test_pinned_rewardkit_shapes_preserve_exact_ids_and_outcomes() -> None:
    assert find_spec("ge_core.harbor.reward_details") is not None
    rows = _parse_reward_details(_details(), scrub=Scrubber())

    assert [(row.dimension, row.criterion_id) for row in rows] == [
        ("mean_score", "ver_alpha"),
        ("mean_score", "ver_beta"),
        ("mean_score", "ver_timeout"),
    ]
    assert rows[0].status is RewardStatus.SCORED
    assert rows[0].score == 1.0
    assert rows[0].weight == 2.0
    assert rows[0].passed is True
    assert rows[0].raw == "yes"
    assert rows[0].reasoning == "kept"
    assert rows[0].kind == "agent"
    assert rows[0].judge_agent == "codex"
    assert rows[0].judge_model == "gpt-5.4-mini"
    assert rows[1].passed is False
    assert rows[2].status is RewardStatus.ERRORED
    assert rows[2].score is None
    assert rows[2].passed is None
    assert rows[2].attempts == 1
    assert "timed out" in (rows[2].error or "")

    components = _parse_reward_details(
        {
            "quality": [
                {"score": 1.0, "criteria": [{"id": "light", "value": 1}]},
                {"score": 0.0, "criteria": [{"id": "heavy", "value": 0}]},
            ]
        },
        scrub=Scrubber(),
    )
    assert [(row.dimension, row.criterion_id) for row in components] == [
        ("quality", "light"),
        ("quality", "heavy"),
    ]


def test_criterion_identity_is_never_scrubbed_or_invented() -> None:
    secret_id = "sk-proj-" + "CriterionIdentity9" * 2
    with pytest.raises(ValueError, match="credential material"):
        _parse_reward_details(
            _details(criterion_id=secret_id), scrub=Scrubber([secret_id])
        )

    assert (
        _parse_reward_details(
            {"mean_score": {"score": 1.0, "criteria": [{"value": 1}]}},
            scrub=Scrubber(),
        )
        == []
    )

    secret = "sk-proj-" + "CriterionReasoning9" * 2
    [first, *_] = _parse_reward_details(
        _details(reasoning=f"judge echoed {secret} " + "x" * 20_000),
        scrub=Scrubber([secret]),
    )
    assert secret not in (first.reasoning or "")
    assert len((first.reasoning or "").encode()) <= 8_192


def test_rewardkit_0_1_8_names_identify_criteria_without_an_id() -> None:
    """rewardkit 0.1.8 writes `id` only when a criterion sets one and always writes
    its `name`, so a judge rubric's criteria arrive keyed by name."""
    rows = _parse_reward_details(
        {
            "recall": {
                "score": 0.0,
                "criteria": [
                    {
                        "name": "pr-720-g01",
                        "value": 0.0,
                        "raw": "no",
                        "weight": 1.0,
                        "description": "Empty mirror list passes installation",
                        "reasoning": "No finding discusses a whitespace-only list.",
                    }
                ],
                "kind": "agent",
                "judge": {"agent": "claude-code", "model": "claude-haiku-5-5"},
            }
        },
        scrub=Scrubber(),
    )

    [row] = rows
    assert (row.dimension, row.criterion_id, row.criterion_name) == (
        "recall",
        "pr-720-g01",
        "pr-720-g01",
    )
    assert (row.score, row.passed, row.raw) == (0.0, False, "no")
    assert row.reasoning == "No finding discusses a whitespace-only list."


def test_programmatic_checks_sharing_a_name_keep_the_judge_rows() -> None:
    """RewardKit names a programmatic check `<function>:<first argument>` and never
    de-duplicates those, so a repeated name is skipped, not the whole document."""
    rows = _parse_reward_details(
        {
            "files": {
                "score": 0.5,
                "criteria": [
                    {"name": "file_contains:a.txt", "value": 1.0, "weight": 1.0},
                    {"name": "file_contains:a.txt", "value": 0.0, "weight": 1.0},
                ],
                "kind": "programmatic",
            },
            "recall": {
                "score": 1.0,
                "criteria": [{"name": "g01", "value": 1.0, "raw": "yes"}],
                "kind": "agent",
            },
        },
        scrub=Scrubber(),
    )

    assert [(row.dimension, row.criterion_id) for row in rows] == [
        ("files", "file_contains:a.txt"),
        ("recall", "g01"),
    ]


@pytest.mark.parametrize("named_first", [True, False])
def test_a_check_named_like_an_explicit_id_yields_in_either_order(
    named_first: bool,
) -> None:
    """A name-only check whose name is another criterion's explicit id is skipped,
    whichever comes first, instead of failing the whole document in one order."""
    named = {"name": "g01", "value": 0.0}
    explicit = {"id": "g01", "name": "Finds the bug", "value": 1.0}
    criteria = [named, explicit] if named_first else [explicit, named]
    rows = _parse_reward_details(
        {"recall": {"score": 1.0, "criteria": criteria, "kind": "agent"}},
        scrub=Scrubber(),
    )

    assert [(row.criterion_id, row.score) for row in rows] == [("g01", 1.0)]


def test_a_non_text_criterion_name_is_rejected_beside_an_explicit_id() -> None:
    """A list name beside an explicit id gets the bounded error, not a TypeError."""
    with pytest.raises(ValueError, match="criterion id must be a non-empty string"):
        _parse_reward_details(
            {
                "recall": {
                    "criteria": [
                        {"id": "g01", "value": 1.0},
                        {"name": ["g01"], "value": 0.0},
                    ]
                }
            },
            scrub=Scrubber(),
        )


def test_an_explicit_empty_criterion_id_is_rejected_not_renamed() -> None:
    """RewardKit writes `id = ""` as given; only a missing id falls back to the name."""
    with pytest.raises(ValueError, match="criterion id must be a non-empty string"):
        _parse_reward_details(
            {"recall": {"criteria": [{"id": "", "name": "g01", "value": 1.0}]}},
            scrub=Scrubber(),
        )


def test_rewardkit_metadata_is_scrubbed_and_bounded() -> None:
    secret = "sk-proj-" + "CriterionMetadata9" * 2
    oversized = f"metadata-{secret}-" + "x" * 20_000
    [row] = _parse_reward_details(
        {
            "mean_score": {
                "score": 1.0,
                "criteria": [{"id": "ver_metadata", "value": 1}],
                "kind": oversized,
                "judge": {"agent": oversized, "model": oversized},
            }
        },
        scrub=Scrubber([secret]),
    )

    for value in (row.kind, row.judge_agent, row.judge_model):
        assert value is not None
        assert secret not in value
        assert len(value.encode()) <= 8_192


@pytest.mark.parametrize("error", ["", "   \t\n"])
def test_blank_rewardkit_error_is_normalized_to_scored(error: str) -> None:
    [row] = _parse_reward_details(
        {
            "mean_score": {
                "score": 1.0,
                "criteria": [{"id": "ver_blank_error", "value": 1, "error": error}],
            }
        },
        scrub=Scrubber(),
    )

    assert row.status is RewardStatus.SCORED
    assert row.score == 1.0
    assert row.passed is True
    assert row.error is None


def test_terminal_reader_collects_reward_details_evidence(tmp_path) -> None:
    payload = _trial_payload()
    details = _details()
    _write_terminal_trial(tmp_path, payload, details=details)

    candidate = _terminal_candidate(tmp_path)

    assert candidate.evidence.reward_details == details


def test_terminal_reader_namespaces_step_reward_details(tmp_path) -> None:
    payload = _trial_payload()
    payload["verifier_result"] = None
    payload["step_results"] = [
        {
            "step_name": "review",
            "verifier_result": {"rewards": {"quality": 1.0}},
        }
    ]
    _write_terminal_trial(tmp_path, payload, details=None)
    step_verifier = (
        tmp_path / str(payload["trial_name"]) / "steps" / "review" / "verifier"
    )
    step_verifier.mkdir(parents=True)
    step_verifier.joinpath("reward-details.json").write_text(
        json.dumps(
            {
                "quality": {
                    "score": 1.0,
                    "criteria": [{"id": "ver_review", "value": 1}],
                }
            }
        ),
        encoding="utf-8",
    )

    candidate = _terminal_candidate(tmp_path)

    assert candidate.evidence.reward_details == {
        "review/quality": {
            "score": 1.0,
            "criteria": [{"id": "ver_review", "value": 1}],
        }
    }


async def test_reward_details_ingest_is_per_criterion(session, users, tmp_path) -> None:
    payload = _trial_payload()
    _write_terminal_trial(tmp_path, payload, details=_details())

    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )

    rewards = dict(
        (
            await session.execute(
                sa.select(TrialReward.dimension, TrialReward.value).where(
                    TrialReward.trial_id == TRIAL_ID
                )
            )
        )
        .tuples()
        .all()
    )
    assert rewards == {"mean_score": 0.5, "reward": 0.5}
    trial = await session.get(Trial, TRIAL_ID)
    assert "_ge_reward_details" not in trial.harbor_payload

    rows = list(
        await session.scalars(
            sa.select(_criterion_table()).order_by(_criterion_table().criterion_id)
        )
    )
    assert [row.criterion_id for row in rows] == [
        "ver_alpha",
        "ver_beta",
        "ver_timeout",
    ]
    alpha = rows[0]
    assert alpha.dimension == "mean_score"
    assert alpha.score == 1.0
    assert alpha.weight == 2.0
    assert alpha.passed is True
    assert alpha.reasoning == "kept"


async def test_trial_detail_uses_retained_atif_metrics_when_harbor_omits_them(
    client, session, users, tmp_path
) -> None:
    payload = _trial_payload()
    payload["agent_result"] = {
        "n_input_tokens": None,
        "n_cache_tokens": None,
        "n_output_tokens": None,
        "cost_usd": None,
    }
    _write_terminal_trial(tmp_path, payload, details=_details())
    trial_dir = tmp_path / str(payload["trial_name"])
    agent_dir = trial_dir / "agent"
    agent_dir.mkdir()
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.7",
                "final_metrics": {
                    "total_prompt_tokens": 120,
                    "total_cached_tokens": 40,
                    "total_completion_tokens": 30,
                    "total_cost_usd": 0.73,
                },
            }
        ),
        encoding="utf-8",
    )
    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )
    await session.commit()

    body = (
        await client.get(f"/trials/{TRIAL_ID}", headers=as_user("dev-contributor"))
    ).json()

    assert body["cost_usd"] == 0.73
    assert body["cost_measurement_source"] == "atif_final_metrics"
    assert body["n_input_tokens"] == 120
    assert body["n_cache_tokens"] == 40
    assert body["n_output_tokens"] == 30


async def test_trial_detail_carries_the_cli_resolved_model_alongside_the_alias(
    client, session, users, tmp_path
) -> None:
    """Trajectory shape per lane-191 brief, citing a real gcpbatch retained run
    (`.ge-data/runs/gcpbatch/.../agent/trajectory.json`)."""
    payload = _trial_payload()
    payload["agent_info"]["model_info"] = {
        "name": "anthropic/sonnet",
        "provider": "anthropic",
    }
    _write_terminal_trial(tmp_path, payload, details=_details())
    trial_dir = tmp_path / str(payload["trial_name"])
    agent_dir = trial_dir / "agent"
    agent_dir.mkdir()
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps(
            {
                "agent": {
                    "name": "claude-code",
                    "version": "2.1.246",
                    "model_name": "claude-sonnet-5",
                }
            }
        ),
        encoding="utf-8",
    )
    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )
    await session.commit()

    body = (
        await client.get(f"/trials/{TRIAL_ID}", headers=as_user("dev-contributor"))
    ).json()

    assert body["model_name"] == "anthropic/sonnet"
    assert body["resolved_model_name"] == "claude-sonnet-5"


async def _ingest_pinned(
    client,
    session,
    tmp_path: Path,
    *,
    harness: str,
    pinned: str | None,
    reported: str,
    trajectory_agent: str | None = None,
    config_agent: str | None = None,
    echoed: str | None = None,
) -> dict:
    """Harbor echoes a pin as ``agent_info.version`` and keeps it in
    ``config.agent.kwargs``; the trajectory carries the CLI's own report."""
    payload = _trial_payload()
    payload["agent_info"] = {"name": harness, "version": echoed or pinned or reported}
    kwargs = {"version": pinned} if pinned is not None else {}
    payload["config"] = {"agent": {"name": config_agent or harness, "kwargs": kwargs}}
    _write_terminal_trial(tmp_path, payload, details=_details())
    agent_dir = tmp_path / str(payload["trial_name"]) / "agent"
    agent_dir.mkdir()
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps(
            {"agent": {"name": trajectory_agent or harness, "version": reported}}
        ),
        encoding="utf-8",
    )
    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )
    await session.commit()
    return (
        await client.get(f"/trials/{TRIAL_ID}", headers=as_user("dev-contributor"))
    ).json()


async def test_a_trial_that_ran_another_release_than_pinned_is_a_mismatch(
    client, session, users, tmp_path
) -> None:
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="claude-code",
        pinned="2.1.280",
        reported="2.1.279",
    )

    assert body["agent_version"] == "2.1.280"
    assert body["reported_agent_version"] == "2.1.279"
    assert body["agent_version_check"] == "mismatch"


async def test_a_trial_that_ran_its_pinned_release_matches(
    client, session, users, tmp_path
) -> None:
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="codex",
        pinned="0.156.1",
        reported="0.156.1",
    )

    assert body["reported_agent_version"] == "0.156.1"
    assert body["agent_version_check"] == "match"


async def test_an_echoing_harness_is_unverified_and_its_echo_is_not_stored(
    client, session, users, tmp_path
) -> None:
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="gemini-cli",
        pinned="0.40.0",
        reported="0.40.0",
    )

    assert body["reported_agent_version"] is None
    assert body["agent_version_check"] == "unverified"


@pytest.mark.parametrize("reported", ["unknown", "2.1.280; id", "sk-ant-api03-x"])
async def test_an_unusable_report_leaves_a_pinned_trial_unverified(
    client, session, users, tmp_path, reported: str
) -> None:
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="claude-code",
        pinned="2.1.280",
        reported=reported,
    )

    assert body["reported_agent_version"] is None
    assert body["agent_version_check"] == "unverified"


async def test_a_report_from_another_clis_trajectory_is_not_evidence(
    client, session, users, tmp_path
) -> None:
    """Codex, PR 492: a stale or copied trajectory names a different agent."""
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="claude-code",
        pinned="2.1.280",
        reported="2.1.279",
        trajectory_agent="codex",
    )

    assert body["reported_agent_version"] is None
    assert body["agent_version_check"] == "unverified"


async def test_a_pin_from_another_clis_config_is_not_checked(
    client, session, users, tmp_path
) -> None:
    """Codex, PR 492: a codex config's version is not a claude-code pin."""
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="claude-code",
        pinned="2.1.280",
        reported="2.1.279",
        config_agent="codex",
    )

    assert body["agent_version_check"] is None


async def test_a_pin_harbor_did_not_echo_is_unverified_not_blank(
    client, session, users, tmp_path
) -> None:
    """Codex, PR 492: no match or mismatch against a pin Harbor did not echo; code
    review, PR 499: a blank verdict reads as unpinned, so it is unverified."""
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="claude-code",
        pinned="2.1.280",
        reported="2.1.279",
        echoed="2.1.270",
    )

    assert body["agent_version"] == "2.1.270"
    assert body["agent_version_check"] == "unverified"


def test_a_trials_trajectory_is_parsed_once(tmp_path, monkeypatch) -> None:
    """Codex, PR 492: the model name and version come from one parse."""
    payload = _trial_payload()
    _write_terminal_trial(tmp_path, payload, details=_details())
    agent_dir = tmp_path / str(payload["trial_name"]) / "agent"
    agent_dir.mkdir()
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps({"agent": {"name": "codex", "version": "0.156.1"}}),
        encoding="utf-8",
    )
    parse = retained_readers._atif_document
    calls: list[Path] = []

    def counted(agent_path: Path):
        """Count retained trajectory parses without changing evidence."""
        calls.append(agent_path)
        return parse(agent_path)

    monkeypatch.setattr(retained_readers, "_atif_document", counted)

    candidate = _terminal_candidate(tmp_path)

    assert len(calls) == 1
    assert candidate.evidence.reported_agent_version == "0.156.1"


async def test_an_unpinned_trial_records_its_report_without_a_check(
    client, session, users, tmp_path
) -> None:
    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="claude-code",
        pinned=None,
        reported="2.1.246",
    )

    assert body["reported_agent_version"] == "2.1.246"
    assert body["agent_version_check"] is None


async def test_reward_details_must_bind_to_a_terminal_dimension(
    session, users, tmp_path
) -> None:
    payload = _trial_payload()
    payload["verifier_result"] = {"rewards": {"other_score": 0.5}}
    _write_terminal_trial(tmp_path, payload, details=_details())

    candidate = _terminal_candidate(tmp_path)
    await _ingest_candidate(session, candidate)

    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(_criterion_table()))
        == 0
    )


async def test_criterion_ids_join_to_gt_grades(session, users, tmp_path) -> None:
    payload = _trial_payload()
    _write_terminal_trial(tmp_path, payload, details=_details())
    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )
    session.add(
        GtGrade(
            trial_id=TRIAL_ID,
            criterion_id="ver_beta",
            dimension="mean_score",
            score=1.0,
            is_binary=True,
            grader_id="dev-reviewer",
        )
    )
    await session.flush()

    joined = (
        await session.execute(
            sa.select(
                _criterion_table().criterion_id,
                _criterion_table().score,
                GtGrade.score,
            ).join(
                GtGrade,
                sa.and_(
                    GtGrade.trial_id == _criterion_table().trial_id,
                    GtGrade.criterion_id == _criterion_table().criterion_id,
                ),
            )
        )
    ).tuples()
    assert joined.all() == [("ver_beta", 0.0, 1.0)]


async def test_ingest_is_idempotent_and_replaces_stale_criteria(
    session, users, tmp_path
) -> None:
    payload = _trial_payload()
    _write_terminal_trial(tmp_path, payload, details=_details())
    candidate = _terminal_candidate(tmp_path)
    await _ingest_candidate(session, candidate)
    await _ingest_candidate(session, candidate)

    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(_criterion_table()))
        == 3
    )

    replacement: dict[str, object] = {
        "mean_score": {
            "score": 0.0,
            "criteria": [{"id": "ver_new", "name": "new", "value": 0}],
            "kind": "programmatic",
        }
    }
    updated = _trial_payload(reward=0.0)
    _write_terminal_trial(tmp_path, updated, details=replacement)
    candidate = _terminal_candidate(tmp_path)
    await _ingest_candidate(session, candidate)

    rows = list(await session.scalars(sa.select(_criterion_table())))
    assert [(row.criterion_id, row.score) for row in rows] == [("ver_new", 0.0)]


async def test_terminal_snapshot_without_details_clears_stale_criteria(
    session, users, tmp_path
) -> None:
    payload = _trial_payload()
    _write_terminal_trial(tmp_path, payload, details=_details())
    candidate = _terminal_candidate(tmp_path)
    await _ingest_candidate(session, candidate)

    _write_terminal_trial(tmp_path, payload, details=None)
    candidate = _terminal_candidate(tmp_path)
    await _ingest_candidate(session, candidate)

    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(_criterion_table()))
        == 0
    )


async def test_void_trial_yields_no_criterion_rows_and_a_void_state(
    session, users, tmp_path
) -> None:
    payload = _trial_payload()
    _write_terminal_trial(tmp_path, payload, details=_details())
    candidate = _terminal_candidate(tmp_path)
    await _ingest_candidate(session, candidate)

    void = _trial_payload(reward=None, exception_type="RewardFileNotFoundError")
    _write_terminal_trial(tmp_path, void, details=None)
    candidate = _terminal_candidate(tmp_path)
    await _ingest_candidate(session, candidate)

    trial = await session.get(Trial, TRIAL_ID)
    assert trial.exception_type == "RewardFileNotFoundError"
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(_criterion_table()))
        == 0
    )


async def test_credential_shaped_resolved_model_name_is_not_persisted(
    client, session, users, tmp_path
) -> None:
    """CodeRabbit, PR 262: the sidecar value crosses the persistence boundary
    scrubbed, like every other trajectory-derived string."""
    payload = _trial_payload()
    payload["agent_info"]["model_info"] = {
        "name": "anthropic/sonnet",
        "provider": "anthropic",
    }
    _write_terminal_trial(tmp_path, payload, details=_details())
    agent_dir = tmp_path / str(payload["trial_name"]) / "agent"
    agent_dir.mkdir()
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps(
            {
                "agent": {
                    "name": "claude-code",
                    "version": "2.1.246",
                    "model_name": "sk-ant-api03-" + "Q4mZ7pLx" * 8,
                }
            }
        ),
        encoding="utf-8",
    )
    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )
    await session.commit()

    body = (
        await client.get(f"/trials/{TRIAL_ID}", headers=as_user("dev-contributor"))
    ).json()
    assert body["resolved_model_name"] is None


async def test_an_oversized_resolved_model_name_is_not_persisted(
    client, session, users, tmp_path
) -> None:
    """Codex, PR 262: the sidecar value is bounded like a submitted model name."""
    payload = _trial_payload()
    payload["agent_info"]["model_info"] = {
        "name": "anthropic/sonnet",
        "provider": "anthropic",
    }
    _write_terminal_trial(tmp_path, payload, details=_details())
    agent_dir = tmp_path / str(payload["trial_name"]) / "agent"
    agent_dir.mkdir()
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps({"agent": {"name": "claude-code", "model_name": "m" * 5000}}),
        encoding="utf-8",
    )
    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )
    await session.commit()
    body = (
        await client.get(f"/trials/{TRIAL_ID}", headers=as_user("dev-contributor"))
    ).json()
    assert body["resolved_model_name"] is None


async def test_a_resolved_model_name_matching_a_run_secret_is_not_persisted(
    client, session, users, tmp_path
) -> None:
    """Codex, PR 262: a compromised agent writing its own token as model_name
    must not publish it through the trial view; the run-credential scrubber
    decides, not the shape regex."""
    token = "rtQ4mZ7pLxA9xKd3" * 3
    payload = _trial_payload()
    payload["agent_info"]["model_info"] = {
        "name": "openai/gpt-5.4",
        "provider": "openai",
    }
    _write_terminal_trial(tmp_path, payload, details=_details())
    agent_dir = tmp_path / str(payload["trial_name"]) / "agent"
    agent_dir.mkdir()
    agent_dir.joinpath("trajectory.json").write_text(
        json.dumps({"agent": {"name": "codex", "model_name": token}}), encoding="utf-8"
    )
    candidate = _terminal_candidate(tmp_path)
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        scrub=Scrubber([token]),
        _evidence=candidate.evidence,
    )
    await session.commit()
    body = (
        await client.get(f"/trials/{TRIAL_ID}", headers=as_user("dev-contributor"))
    ).json()
    assert body["resolved_model_name"] is None


def test_batch_grader_incomplete_reader_keeps_verifier_stdout_for_diagnosis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attested-incomplete grader allows no sidecars, but its stdout names
    why the judge did not score; the loader reads it for diagnosis only."""
    grader = tmp_path / "grader"
    payload = _trial_payload(reward=None)
    _write_terminal_trial(grader, payload, details={"mean_score": {"score": 1.0}})
    stdout = grader / str(payload["trial_name"]) / "verifier" / "test-stdout.txt"
    stdout.write_text(
        "[verifier] grading\n"
        "    | ValueError: Agent CLI 'codex' exited with code 1: model: gpt-5.4-mini\n"
        '    | ERROR: {"type":"error","status":400,"error":{"message":"The '
        "'gpt-5.4-mini' model is not supported when using Codex with a ChatGPT "
        'account."}}\n'
        "[verifier] NOT SCORED: rewardkit exited 1\n"
    )
    monkeypatch.setattr(results, "batch_job_dir", lambda _: tmp_path)
    monkeypatch.setattr(results, "agent_phase_window", lambda _: None)
    monkeypatch.setattr(results, "agent_phase_result", lambda _: None)
    monkeypatch.setattr(
        results,
        "inspect_batch_runs",
        lambda *args, **kwargs: {
            TRIAL_ID: FilesystemEvidence("invalid", "batch_grader_incomplete", False)
        },
    )

    candidate = _terminal_candidate(grader)

    assert candidate.evidence.reward_details is None
    assert candidate.evidence.reward_details_present is False
    assert candidate.evidence.reward_errors is None
    assert "model is not supported" in (candidate.evidence.verifier_stdout or "")


_REGRADE_STDOUT = (
    Path(__file__).parents[3]
    / "packages/ge-core/tests/fixtures/regrade_verifier_stdout"
)


def test_regrade_only_reader_keeps_verifier_stdout_for_diagnosis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A regrade that never finished grading reads no sidecars (job 8228b53f); its
    stdout still names why."""
    grader = tmp_path / "grader"
    payload = _trial_payload(reward=None)
    payload["verifier_result"] = None
    _write_terminal_trial(grader, payload, details=None)
    stdout = grader / str(payload["trial_name"]) / "verifier" / "test-stdout.txt"
    stdout.write_text((_REGRADE_STDOUT / "bart.txt").read_text())
    monkeypatch.setattr(results, "batch_job_dir", lambda _: tmp_path)
    monkeypatch.setattr(results, "agent_phase_window", lambda _: None)
    monkeypatch.setattr(results, "agent_phase_result", lambda _: None)
    monkeypatch.setattr(
        results,
        "inspect_batch_runs",
        lambda *args, **kwargs: {
            TRIAL_ID: FilesystemEvidence(
                "invalid", "batch_regrade_agent_elsewhere", False
            )
        },
    )

    candidate = _terminal_candidate(grader)

    assert candidate.evidence.reward_details is None
    assert candidate.evidence.reward_errors is None
    assert "API-key authentication is disabled" in (
        candidate.evidence.verifier_stdout or ""
    )


def test_an_unfinished_regrade_reads_no_files_in_shared_mode() -> None:
    """Review, PR 1299: the shared-verifier fallback must not reopen what the per-trial
    check closed, or a raised trial's partial rewards would be stored."""
    evidence = FilesystemEvidence("invalid", "batch_regrade_agent_elsewhere", False)

    assert not results._reads_verifier_files(
        evidence, {"verifier_environment_mode": "shared"}
    )


_APEX_VERIFIER = "ver_76649e1997c84be4859591a617c9627d"


def _write_apex_trial(root: Path, bundles: Path) -> dict[str, object]:
    """The files `apex-agents-v1.1-grader:0.1.0` left for job 55380b97 (451)."""
    payload = _trial_payload(reward=None)
    payload["verifier_result"] = {"rewards": {"reward": 0.0, _APEX_VERIFIER: 0.0}}
    _write_terminal_trial(root, payload, details=None)
    trial_dir = root / str(payload["trial_name"])
    bundle = "sha256-" + "c" * 64
    (trial_dir / "config.json").write_text(
        json.dumps({"task": {"path": f"/work/bundles/{bundle}"}}), encoding="utf-8"
    )
    (trial_dir / "verifier" / "grade_details.json").write_text(
        json.dumps(
            {
                "grading_run_id": "gr_task_3f38c565dc4b441588e6a6fea6bf9a10",
                "grading_run_status": "completed",
                "verifier_results": [
                    {
                        "verifier_id": _APEX_VERIFIER,
                        "verifier_version": 1,
                        "score": 0.0,
                        "verifier_result_values": {
                            "judge_grade": "fail",
                            "grade_rationale": "## Evidence\nA different figure.",
                            "evaluated_artifacts": "",
                            "grading_target_unresolved": False,
                        },
                        "status": "ok",
                        "message": "",
                    }
                ],
                "scoring_results": {"final_score": 0.0},
            }
        ),
        encoding="utf-8",
    )
    tests = bundles / bundle / "tests"
    tests.mkdir(parents=True)
    (tests / "grading_config.json").write_text(
        json.dumps(
            {
                "grading_settings": {"llm_judge_model": "vertex_ai/gemini-2.5-flash"},
                "verifiers": [
                    {
                        "verifier_id": _APEX_VERIFIER,
                        "verifier_values": {"criteria": "States the impact is $7.1M"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return payload


async def test_a_grade_details_grader_ingests_criteria_and_reasoning(
    session, users, tmp_path
) -> None:
    jobs, bundles = tmp_path / "jobs", tmp_path / "bundles"
    _write_apex_trial(jobs, bundles)

    [candidate] = _read_trial_results(jobs, task_bundle_root=bundles).candidates
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )

    [row] = list(await session.scalars(sa.select(_criterion_table())))
    assert (row.dimension, row.criterion_id) == ("reward", _APEX_VERIFIER)
    assert row.description == "States the impact is $7.1M"
    assert row.reasoning == "## Evidence\nA different figure."
    assert row.passed is False and row.raw == "fail"
    assert row.judge_model is None


@pytest.mark.parametrize("step", [None, "research"])
async def test_a_tasks_rubric_is_read_from_its_manifest_though_never_materialised(
    session, users, tmp_path, step
) -> None:
    """SN-U11: details no longer depend on whether a gate happened to cache the
    task here; the job's own task is read from the store. Red before: None."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services.results import _task_trees
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import bundle_path, task_reference
    from ge_core.ports.runner import RunStatus

    jobs, bundles = tmp_path / "jobs", tmp_path / "bundles"
    payload = _write_apex_trial(jobs, bundles)
    if step:
        task_root = bundles / ("sha256-" + "c" * 64)
        step_tests = task_root / "steps" / step / "tests"
        step_tests.mkdir(parents=True)
        (task_root / "tests/grading_config.json").rename(
            step_tests / "grading_config.json"
        )
        trial_root = jobs / str(payload["trial_name"])
        step_verifier = trial_root / "steps" / step / "verifier"
        step_verifier.mkdir(parents=True)
        (trial_root / "verifier/grade_details.json").rename(
            step_verifier / "grade_details.json"
        )
        payload["verifier_result"] = {"rewards": {"reward": 0.0, f"{step}/reward": 0.0}}
        (trial_root / "result.json").write_text(json.dumps(payload))
    bucket = LocalFileStorage(tmp_path / "cas")
    stored = await bucket.put_dir_layered(bundles / ("sha256-" + "c" * 64))
    shutil.rmtree(bundles)  # never materialised on this host
    (jobs / str(payload["trial_name"]) / "config.json").write_text(
        json.dumps(
            {"task": {"path": str(bundle_path(Path("/data/bundles"), stored.digest))}}
        ),
        encoding="utf-8",
    )
    job = JobSubmission(
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={"tasks": [{"path": task_reference(stored.digest)}]},
    )
    session.add(job)
    await session.flush()

    trees = await _task_trees(session, job.job_id, bucket)
    [candidate] = _read_trial_results(jobs, task_trees=trees).candidates

    details = candidate.evidence.reward_details
    assert details is not None
    dimension = f"{step}/reward" if step else "reward"
    assert (
        details[dimension]["criteria"][0]["description"] == "States the impact is $7.1M"
    )
    assert isinstance(candidate.result, dict)
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )
    [row] = list(await session.scalars(sa.select(_criterion_table())))
    assert row.dimension == dimension
    assert row.description == "States the impact is $7.1M"
    assert row.reasoning == "## Evidence\nA different figure."


_ARG_LIMIT = "LLM grading failed: [Errno 7] Argument list too long: 'claude'"


def _crash_apex_trial(root: Path, bundles: Path, *, passed: int) -> None:
    """Trial 0018d0bb's grader output (1545): one crashed check plus `passed` passing
    ones, the run `error`, and `final_score` 0.0 written to the reward anyway."""
    _write_apex_trial(root, bundles)
    path = root / "widget__criteria" / "verifier" / "grade_details.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    judged = document["verifier_results"][0]
    passes = [
        {**judged, "verifier_id": f"ver_pass_{index}", "score": 1.0}
        for index in range(passed)
    ]
    crashed = {
        **judged,
        "verifier_result_values": {"verifier_crashed": True},
        "status": "error",
        "message": _ARG_LIMIT,
    }
    document["grading_run_status"] = "error"
    document["verifier_results"] = [*passes, crashed]
    document["scoring_results"] = {
        "final_score": 0.0,
        "scoring_method_result_values": {
            "error": f"Cannot compute score: 1 verifier(s) had errors:\n- {_ARG_LIMIT}"
        },
    }
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize("timed_out", [False, True])
@pytest.mark.parametrize("passed", [0, 5])
async def test_a_grader_that_crashed_stores_a_failed_attempt_not_a_zero(
    session, users, tmp_path, passed, timed_out
) -> None:
    """1545: 84 such trials were stored as scored 0.0 with no sign of the crash, and
    counted in means, agent timeout or not. Red before: the reward row was `scored`."""
    jobs, bundles = tmp_path / "jobs", tmp_path / "bundles"
    _crash_apex_trial(jobs, bundles, passed=passed)

    [candidate] = _read_trial_results(jobs, task_bundle_root=bundles).candidates
    assert isinstance(candidate.result, dict)
    if timed_out:
        candidate.result["finished_at"] = "2026-11-13T12:00:00+00:00"
        candidate.result["exception_info"] = {
            "exception_type": "AgentTimeoutError",
            "exception_message": "Agent timed out",
        }
    await ingest_trial_result(
        session,
        candidate.result,
        submitted_by="dev-contributor",
        _evidence=candidate.evidence,
    )

    rewards = list(await session.scalars(sa.select(TrialReward)))
    assert rewards and all(row.status == RewardStatus.ERRORED for row in rewards)
    assert {(row.value, row.error, row.kind) for row in rewards} == {
        (None, "verifier_not_scored", "agent_failed")
    }
    trial = await session.get(Trial, TRIAL_ID)
    assert trial is not None
    assert trial.harbor_payload["_ge_attempt_outcome"] == "failed"
    assert trial.harbor_payload["_ge_attempt_failure"] == {
        "phase": "verifier",
        "code": "verifier_not_scored",
        "message": f"1 of {passed + 1} checks errored: {_ARG_LIMIT}",
        "retryable": True,
    }
    assert not list(await session.scalars(sa.select(_criterion_table())))


def test_a_recorded_task_path_outside_our_bundle_root_is_not_read(tmp_path) -> None:
    jobs, bundles = tmp_path / "jobs", tmp_path / "bundles"
    payload = _write_apex_trial(jobs, bundles)
    elsewhere = tmp_path / "elsewhere"
    (bundles / ("sha256-" + "c" * 64)).rename(elsewhere)
    (jobs / str(payload["trial_name"]) / "config.json").write_text(
        json.dumps({"task": {"path": str(elsewhere)}}), encoding="utf-8"
    )

    [candidate] = _read_trial_results(jobs, task_bundle_root=bundles).candidates

    details = candidate.evidence.reward_details
    assert details is not None
    assert details["reward"]["criteria"][0]["description"] is None


def test_no_host_directory_is_read_for_a_task_unless_a_caller_names_one(
    tmp_path,
) -> None:
    """SN-U11: ingest reads a task from its manifest; a host's bundle root is read
    only where an operator tool names one, never as a silent default."""
    jobs, bundles = tmp_path / "jobs", tmp_path / "bundles"
    _write_apex_trial(jobs, bundles)

    [candidate] = _read_trial_results(jobs).candidates

    details = candidate.evidence.reward_details
    assert details is not None
    assert details["reward"]["criteria"][0]["description"] is None


def test_a_bundle_symlinked_out_of_our_root_is_not_the_task(tmp_path) -> None:
    """PR 445 T7."""
    jobs, bundles = tmp_path / "jobs", tmp_path / "bundles"
    _write_apex_trial(jobs, bundles)
    name = "sha256-" + "c" * 64
    (bundles / name).rename(tmp_path / "elsewhere")
    (bundles / name).symlink_to(tmp_path / "elsewhere")

    [candidate] = _read_trial_results(jobs, task_bundle_root=bundles).candidates

    details = candidate.evidence.reward_details
    assert details is not None
    assert details["reward"]["criteria"][0]["description"] is None


def test_incomplete_batch_grader_retains_source_agent_usage(tmp_path, monkeypatch):
    """Agent receipts survive grader failure without admitting verifier sidecars."""
    grader = tmp_path / "grader"
    payload = _trial_payload(reward=None)
    _write_terminal_trial(grader, payload, details={"mean_score": {"score": 1.0}})
    source = tmp_path / "agent-phase"
    for name in ("first", "second"):
        path = source / "steps" / name / "agent/trajectory.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "agent": {"name": "codex", "model_name": "gpt-5.5"},
                    "final_metrics": {
                        "total_prompt_tokens": 100,
                        "total_cost_usd": 0.5,
                    },
                }
            )
        )
    monkeypatch.setattr(results, "batch_job_dir", lambda _: tmp_path)
    monkeypatch.setattr(results, "agent_phase_window", lambda _: None)
    monkeypatch.setattr(results, "agent_phase_result", lambda _: {"agent_result": {}})
    monkeypatch.setattr(results, "agent_phase_trial_dir", lambda _: source)
    monkeypatch.setattr(
        results,
        "inspect_batch_runs",
        lambda *a, **kw: {
            TRIAL_ID: FilesystemEvidence("invalid", "batch_grader_incomplete", False)
        },
    )
    evidence = _terminal_candidate(grader).evidence
    assert evidence.authority == "invalid"
    assert evidence.reward_details is None
    assert evidence.reward_errors is None
    assert evidence.retained_metrics is not None
    assert evidence.retained_metrics["total_trajectories"] == 2
    assert evidence.retained_metrics["known_prompt_tokens"] == 200
    assert evidence.atif_final_metrics["total_cost_usd"] == 1.0
