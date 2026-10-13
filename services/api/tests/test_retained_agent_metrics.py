"""Retained multi-step agent metadata is read without inventing missing totals."""

import json

import pytest

from ge_api.services import results


def _write(path, payload):
    """Write one bounded fixture in the retained artifact layout."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def test_multistep_cost_is_the_sum_of_complete_step_measurements(tmp_path):
    """A complete set of step totals contributes once to the trial cost."""
    for name, cost in [("first", 0.25), ("second", 0.75)]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {
                "final_metrics": {"total_cost_usd": cost, "total_prompt_tokens": 10},
            },
        )
    assert results.collect_atif_final_metrics(tmp_path) == {
        "total_cost_usd": 1.0,
        "total_prompt_tokens": 20,
    }


def test_partial_step_cost_is_not_a_trial_total(tmp_path):
    """Missing cost must remain unknown, even when another step has a cost."""
    _write(
        tmp_path / "steps/first/agent/trajectory.json",
        {
            "final_metrics": {"total_cost_usd": 0.25},
        },
    )
    _write(tmp_path / "steps/second/agent/trajectory.json", {"final_metrics": None})
    assert (results.collect_atif_final_metrics(tmp_path) or {}).get(
        "total_cost_usd"
    ) is None


def test_retained_codex_effort_comes_from_each_step_session(tmp_path):
    """The CLI's recorded effort overrides an absent launch flag without guessing."""
    for name, effort in [("first", "high"), ("second", "medium")]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {
                "agent": {"name": "codex"},
            },
        )
        _write(
            tmp_path / "steps" / name / "agent/sessions/run.jsonl",
            {
                "type": "turn_context",
                "payload": {"effort": effort},
            },
        )
    assert results.collect_reasoning_efforts(tmp_path) == ("high", "medium")


def test_root_total_is_not_added_to_step_totals(tmp_path):
    """A root summary already represents the whole trial."""
    _write(
        tmp_path / "agent/trajectory.json", {"final_metrics": {"total_cost_usd": 1.0}}
    )
    _write(
        tmp_path / "steps/first/agent/trajectory.json",
        {"final_metrics": {"total_cost_usd": 1.0}},
    )
    assert results.collect_atif_final_metrics(tmp_path) == {"total_cost_usd": 1.0}


async def test_ingest_retains_only_collected_reasoning(session, users):
    """A submitted result cannot spoof the reserved trajectory projection."""
    from uuid import uuid4

    from test_transcript_projection_rows import _result

    from ge_api.db.tables import Trial

    trial_id = uuid4()
    payload = {**_result(trial_id), "_ge_reasoning_efforts": ["low"]}
    await results.ingest_trial_result(
        session,
        payload,
        submitted_by="dev-admin",
        _evidence=results._TrialEvidence(
            authority="host_attested", reasoning_efforts=("high",)
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.harbor_payload["_ge_reasoning_efforts"] == ["high"]


def test_codex_session_budget_keeps_observed_effort_and_later_atif(
    tmp_path, monkeypatch
):
    """Session limits do not erase known effort or skip later retained metadata."""
    for name, effort in [("first", "high"), ("second", "medium")]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {"agent": {"name": "codex", "extra": {"reasoning_effort": effort}}},
        )
    session = tmp_path / "steps/first/agent/sessions/run.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(" " * 257)
    monkeypatch.setattr(results, "_MAX_ATIF_BYTES", 256)
    assert results.collect_reasoning_efforts(tmp_path) == ("high", "medium")


def test_codex_session_bad_line_does_not_hide_later_turn_context(tmp_path):
    """One truncated event does not invalidate subsequent recorded turn effort."""
    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    session = tmp_path / "agent/sessions/run.jsonl"
    session.parent.mkdir(parents=True)
    event = {"type": "turn_context", "payload": {"effort": "high"}}
    session.write_text("{truncated\n" + json.dumps(event) + "\n")
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


def test_explicit_atif_effort_without_codex_sessions(tmp_path):
    """An agent's explicit ATIF effort is retained without Codex session evidence."""
    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": "terminus-2", "extra": {"reasoning_effort": "low"}}},
    )
    assert results.collect_reasoning_efforts(tmp_path) == ("low",)


def test_missing_step_agent_directory_leaves_trial_cost_unknown(tmp_path):
    """A retained step without agent output still requires its own cost total."""
    _write(
        tmp_path / "steps/first/agent/trajectory.json",
        {"final_metrics": {"total_cost_usd": 0.5}},
    )
    (tmp_path / "steps/second/verifier").mkdir(parents=True)
    assert results.collect_atif_final_metrics(tmp_path) is None


def test_aggregate_trajectory_budget_prevents_any_payload_parse(tmp_path, monkeypatch):
    """Individually bounded step files cannot exceed the shared parsing budget."""
    for name in ("first", "second"):
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {
                "agent": {"name": "codex", "extra": {"reasoning_effort": "high"}},
                "final_metrics": {"total_cost_usd": 0.5},
            },
        )
    monkeypatch.setattr(results, "_MAX_ATIF_BYTES", 160)

    def unexpected_parse(_agent):
        """Fail if an over-budget trial starts allocating parsed payloads."""
        raise AssertionError("over-budget payload parsed")

    monkeypatch.setattr(results, "_atif_document", unexpected_parse)
    assert results.collect_atif_final_metrics(tmp_path) is None
    assert results.collect_reasoning_efforts(tmp_path) == ()


def test_session_file_count_is_bounded_before_opening(tmp_path, monkeypatch):
    """Too many tiny sessions cannot turn bounded bytes into unbounded CAS reads."""
    from pathlib import Path

    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": "codex", "extra": {"reasoning_effort": "high"}}},
    )
    for number in range(3):
        _write(tmp_path / f"agent/sessions/{number}.jsonl", {})
    monkeypatch.setattr(results, "_MAX_RETAINED_SESSION_FILES", 2, raising=False)
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        """Reject session I/O while allowing the bounded ATIF metadata read."""
        assert path.suffix != ".jsonl", "over-budget session opened"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


def test_session_file_count_budget_is_shared_across_steps(tmp_path, monkeypatch):
    """Earlier recorded effort survives when later sessions exhaust the file cap."""
    for name, effort, count in [("first", "high", 1), ("second", "low", 2)]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {"agent": {"name": "codex"}},
        )
        for number in range(count):
            _write(
                tmp_path / "steps" / name / f"agent/sessions/{number}.jsonl",
                {"type": "turn_context", "payload": {"effort": effort}},
            )
    monkeypatch.setattr(results, "_MAX_RETAINED_SESSION_FILES", 2, raising=False)
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


def test_ingestion_metadata_reads_each_trajectory_once(tmp_path, monkeypatch):
    """Both retained projections share a single trajectory read per agent step."""
    trial = tmp_path / "trial"
    _write(
        trial / "result.json",
        {
            "id": "11111111-1111-4111-8111-111111111111",
            "trial_name": "trial",
            "agent_info": {"name": "other"},
            "verifier_environment_mode": "shared",
            "verifier_result": {"rewards": {"reward": 1}},
        },
    )
    for step, effort in [("one", "high"), ("two", "low")]:
        _write(
            trial / "steps" / step / "agent/trajectory.json",
            {
                "agent": {"name": "other", "extra": {"reasoning_effort": effort}},
                "final_metrics": {"total_cost_usd": 0.5},
            },
        )
    reads = []
    original = results._atif_document

    def read_once(agent):
        """Record actual trajectory reads while preserving the parser behavior."""
        reads.append(agent)
        return original(agent)

    monkeypatch.setattr(results, "_atif_document", read_once)
    [candidate] = results._read_trial_results(tmp_path).candidates
    assert candidate.evidence.atif_final_metrics == {"total_cost_usd": 1.0}
    assert candidate.evidence.reasoning_efforts == ("high", "low")
    assert len(reads) == len(set(reads)) == 2


@pytest.mark.parametrize("limit", ["files", "bytes"])
def test_ingestion_session_budget_is_shared_without_discarding_atif(
    tmp_path, monkeypatch, limit
):
    """Later trials keep recorded metrics and ATIF effort after session I/O runs out."""

    monkeypatch.setattr(
        results, "_MAX_RETAINED_SESSION_FILES", 2 if limit == "files" else 10
    )
    for number in range(3):
        trial = tmp_path / f"trial-{number}"
        _write(
            trial / "result.json",
            {
                "id": f"11111111-1111-4111-8111-{number:012d}",
                "trial_name": trial.name,
                "agent_info": {"name": "codex"},
                "verifier_environment_mode": "shared",
                "verifier_result": {"rewards": {"reward": 1}},
            },
        )
        _write(
            trial / "agent/trajectory.json",
            {
                "agent": {"name": "codex", "extra": {"reasoning_effort": "low"}},
                "final_metrics": {"total_cost_usd": 0.5},
            },
        )
        _write(
            trial / "agent/sessions/run.jsonl",
            {
                "type": "turn_context",
                "payload": {"effort": "high", "padding": "x" * 200},
            },
        )
    if limit == "bytes":
        session_bytes = (tmp_path / "trial-0/agent/sessions/run.jsonl").stat().st_size
        monkeypatch.setattr(results, "_MAX_ATIF_BYTES", 2 * session_bytes)
    opened = []
    original = results._open_retained_session

    def open_session(path, *args, **kwargs):
        """Count session objects actually opened, excluding trajectory metadata."""
        if path.suffix == ".jsonl":
            opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(results, "_open_retained_session", open_session)
    candidates = results._read_trial_results(tmp_path).candidates
    assert len(opened) == 2
    assert [candidate.evidence.atif_final_metrics for candidate in candidates] == [
        {"total_cost_usd": 0.5},
        {"total_cost_usd": 0.5},
        {"total_cost_usd": 0.5},
    ]
    assert [candidate.evidence.reasoning_efforts for candidate in candidates] == [
        ("high", "low"),
        ("high", "low"),
        ("low",),
    ]


@pytest.mark.parametrize("manifest", [False, True])
def test_step_inventory_overflow_does_not_restore_root_total(tmp_path, manifest):
    """Oversized inventories are unknown even when a root summary is retained."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    payload = {"final_metrics": {"total_cost_usd": 8.0}}
    _write(tmp_path / "agent/trajectory.json", payload)
    for index in range(1025):
        (tmp_path / "steps" / str(index)).mkdir(parents=True)
    trial = tmp_path
    if manifest:
        trial = ManifestTree(
            tuple(tree_entries(tmp_path)),
            {"agent/trajectory.json": json.dumps(payload).encode()},
        ).root
    assert results.collect_retained_agent_metadata(trial) == (None, ())


def test_manifest_step_inventory_stops_before_materializing_all_entries(tmp_path):
    """The manifest reader stops at overflow rather than sorting the full tree."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    for index in range(1026):
        (tmp_path / "steps" / str(index)).mkdir(parents=True)
    entries = tuple(tree_entries(tmp_path))
    tree = ManifestTree(entries, {})
    consumed = 0

    class CountedChildren:
        """Track indexed children and fail before an oversized inventory is consumed."""

        def __iter__(self):
            """Stop the test if discovery reads past its overflow sentinel."""
            nonlocal consumed
            for path in children:
                consumed += 1
                assert consumed <= 1025, "unbounded step inventory consumed"
                yield path

    class ForbiddenEntries:
        """Reject any repeated scan of the phase-wide manifest."""

        def __iter__(self):
            """Index construction already consumed the phase manifest once."""
            raise AssertionError("phase manifest rescanned")

    children = tree._children["steps"]
    tree._children["steps"] = CountedChildren()
    tree.entries = ForbiddenEntries()
    assert results.collect_retained_agent_metadata(tree.root) == (None, ())
    assert consumed == 1025


@pytest.mark.parametrize("overflow", [False, True])
def test_manifest_sessions_use_lazy_indexed_subtree(tmp_path, overflow):
    """Session discovery ignores unrelated phase entries and stops at file overflow."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    payload = {
        "agent": {"name": "codex", "extra": {"reasoning_effort": "high"}},
        "final_metrics": {"total_cost_usd": 0.5},
    }
    _write(tmp_path / "trial/agent/trajectory.json", payload)
    count = 1026 if overflow else 1
    for index in range(count):
        _write(
            tmp_path / "trial/agent/sessions/nested" / f"{index}.jsonl",
            {"type": "turn_context", "payload": {"effort": "low"}},
        )
    _write(tmp_path / "other/agent/sessions/irrelevant.jsonl", {})
    files = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    tree = ManifestTree(tuple(tree_entries(tmp_path)), files)
    consumed = 0
    children = tree._children["trial/agent/sessions/nested"]

    class CountedChildren:
        """Count only the selected trial's indexed session files."""

        def __iter__(self):
            """Refuse eager enumeration beyond the overflow sentinel."""
            nonlocal consumed
            for path in children:
                consumed += 1
                assert consumed <= 1025, "unbounded session inventory consumed"
                yield path

    class ForbiddenEntries:
        """Reject session globbing or step scans across the whole phase."""

        def __iter__(self):
            """The existing parent index must satisfy all reader traversal."""
            raise AssertionError("phase manifest rescanned")

    tree._children["trial/agent/sessions/nested"] = CountedChildren()
    tree.entries = ForbiddenEntries()
    expected = ("high",) if overflow else ("high", "low")
    assert results.collect_retained_agent_metadata(tree.root / "trial") == (
        {"total_cost_usd": 0.5},
        expected,
    )
    assert consumed == (1025 if overflow else 1)


@pytest.mark.parametrize(
    "harness,effort,expected",
    [
        ("claude-code", "ultracode", ("ultracode",)),
        ("codex", "ultracode", ()),
        ("claude-code", "private-value", ()),
    ],
)
def test_retained_effort_uses_harness_registry(tmp_path, harness, effort, expected):
    """Harness choices survive while arbitrary metadata stays private."""
    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": harness, "extra": {"reasoning_effort": effort}}},
    )
    assert results.collect_reasoning_efforts(tmp_path) == expected


def test_unreadable_step_inventory_is_optional(tmp_path, monkeypatch):
    """Unreadable step inventory cannot abort ingestion or revive root totals."""
    _write(tmp_path / "agent/trajectory.json", {"final_metrics": {"total_cost_usd": 1}})
    original = results.os.scandir

    def denied(path):
        """Deny only the step inventory."""
        if str(path).endswith("/steps"):
            raise PermissionError("unreadable retained steps")
        return original(path)

    monkeypatch.setattr(results.os, "scandir", denied)
    assert results.collect_retained_agent_metadata(tmp_path) == (None, ())


def test_session_huge_integer_is_optional(tmp_path):
    """A malformed JSON integer cannot hide later valid explicit effort."""
    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    path = tmp_path / "agent/sessions/run.jsonl"
    path.parent.mkdir()
    path.write_text(
        '{"bad":'
        + "1" * 5000
        + "}\n"
        + json.dumps({"type": "turn_context", "payload": {"effort": "high"}})
    )
    assert results.collect_retained_agent_metadata(tmp_path) == (None, ("high",))


def test_special_session_is_never_opened_blocking(tmp_path, monkeypatch):
    """A retained FIFO must be rejected before any blocking text open."""
    import os
    from pathlib import Path

    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    path = tmp_path / "agent/sessions/run.jsonl"
    path.parent.mkdir()
    os.mkfifo(path)
    original = Path.open

    def guarded(path, *args, **kwargs):
        """Fail instead of hanging if the old blocking FIFO open is attempted."""
        if path.name == "run.jsonl":
            raise AssertionError("blocking FIFO open attempted")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    assert results.collect_retained_agent_metadata(tmp_path) == (None, ())


def test_manifest_session_nonmatches_are_bounded(tmp_path):
    """Nonmatching entries consume the same traversal allowance as JSONL files."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    _write(tmp_path / "agent/sessions/ignored.txt", {})
    files = {"agent/trajectory.json": (tmp_path / "agent/trajectory.json").read_bytes()}
    tree = ManifestTree(tuple(tree_entries(tmp_path)), files)
    children = tree._children["agent/sessions"]
    count = 0

    class ManyNonmatches:
        """Represent a large directory without allocating a large fixture."""

        def __iter__(self):
            """Reject traversal beyond the entry allowance."""
            nonlocal count
            for _ in range(4097):
                count += 1
                assert count <= 4096, "unbounded nonmatching session traversal"
                yield from children

    tree._children["agent/sessions"] = ManyNonmatches()
    assert results.collect_retained_agent_metadata(tree.root) == (None, ())
    assert count == 4096
