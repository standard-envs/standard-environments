"""`with_agent_tree`: a trial tree with no agent trajectory reads the agent phase's."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, with_agent_tree


def _tree(root, *, transcript: bool) -> ResolvedTrialArtifacts:
    """A local trial tree under *root*, with an agent trajectory when *transcript*."""
    trial_dir = root / "trial"
    (trial_dir / "agent").mkdir(parents=True)
    if transcript:
        (trial_dir / "agent" / "trajectory.json").write_text(
            json.dumps({"schema_version": "ATIF-v1.7", "steps": []})
        )
    return ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=trial_dir,
        job_dir=root,
        agent_name="codex",
        reference=SimpleNamespace(close=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_a_tree_with_a_trajectory_is_kept_without_looking_further(tmp_path):
    """The trial's own transcript wins; the agent phase is never located."""
    own = _tree(tmp_path / "own", transcript=True)
    locate = AsyncMock()

    tree, paths = await with_agent_tree(own, locate)

    assert tree is own
    assert paths == ["agent/trajectory.json"]
    locate.assert_not_awaited()
    own.reference.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_regrade_reads_the_agent_phase_tree(tmp_path):
    """A grader tree with no trajectory is closed and the agent phase's tree is read."""
    own = _tree(tmp_path / "grader", transcript=False)
    agent = _tree(tmp_path / "agent", transcript=True)

    tree, paths = await with_agent_tree(own, AsyncMock(return_value=agent))

    assert tree is agent
    assert paths == ["agent/trajectory.json"]
    own.reference.close.assert_awaited_once()
    agent.reference.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_agent_tree_with_no_trajectory_keeps_the_trial_tree(tmp_path):
    """No agent transcript either: the trial's tree stays and the agent's closes."""
    own = _tree(tmp_path / "grader", transcript=False)
    agent = _tree(tmp_path / "agent", transcript=False)

    tree, paths = await with_agent_tree(own, AsyncMock(return_value=agent))

    assert tree is own
    assert paths == []
    agent.reference.close.assert_awaited_once()
    own.reference.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_agent_phase_keeps_the_trial_tree(tmp_path):
    """A trial that was never regraded has no agent phase to read."""
    own = _tree(tmp_path / "grader", transcript=False)

    tree, paths = await with_agent_tree(own, AsyncMock(return_value=None))

    assert tree is own
    assert paths == []
    own.reference.close.assert_not_awaited()


def test_trajectory_discovery_never_scans_output_archives(tmp_path, monkeypatch):
    """Finding the transcript reads the trace catalog, never the output archives."""
    from ge_api.services import trial_artifacts

    def scanned(_resolved):
        """Fail the test if any output entry is listed."""
        raise AssertionError("output catalog listed")

    monkeypatch.setattr(trial_artifacts, "_output_catalog", scanned)

    assert trial_artifacts.trajectory_paths(_tree(tmp_path, transcript=True)) == [
        "agent/trajectory.json"
    ]


class _Extracted(Exception):
    """Stops `_project_metrics` once extraction is reached."""


def _metrics_session() -> SimpleNamespace:
    """A session with no saved projection."""
    return SimpleNamespace(scalar=AsyncMock(return_value=None), close=AsyncMock())


@pytest.mark.asyncio
async def test_metrics_read_the_agent_tree_of_a_refused_regrade(tmp_path, monkeypatch):
    """Cold reads and saves alike extract from the agent tree and close both trees."""
    from ge_api.services import trace_metrics

    grader = _tree(tmp_path / "grader", transcript=False)
    agent = _tree(tmp_path / "agent", transcript=True)
    trial = SimpleNamespace(harbor_payload={})
    read = []

    async def extract(resolved, _steps):
        """Record which tree is extracted."""
        read.append(resolved)
        raise _Extracted

    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "r")
    monkeypatch.setattr(trace_metrics, "extract_async", extract)
    locate_agent = AsyncMock(return_value=agent)

    with pytest.raises(_Extracted):
        await trace_metrics._project_metrics(
            _metrics_session(),
            uuid4(),
            AsyncMock(return_value=(trial, SimpleNamespace(job_id=uuid4()))),
            AsyncMock(return_value=grader),
            locate_agent,
        )

    assert read == [agent]
    locate_agent.assert_awaited_once_with(trial)
    grader.reference.close.assert_awaited_once()
    agent.reference.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_agent_lookup_closes_the_trial_tree(tmp_path, monkeypatch):
    """The trial tree's bucket client is released when locating the agent tree fails."""
    from ge_api.services import trace_metrics

    grader = _tree(tmp_path / "grader", transcript=False)
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "r")

    with pytest.raises(OSError, match="lane bucket"):
        await trace_metrics._project_metrics(
            _metrics_session(),
            uuid4(),
            AsyncMock(
                return_value=(SimpleNamespace(harbor_payload={}), SimpleNamespace())
            ),
            AsyncMock(return_value=grader),
            AsyncMock(side_effect=OSError("lane bucket unavailable")),
        )

    grader.reference.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_metrics_release_the_connection_before_extracting(tmp_path, monkeypatch):
    """The agent lookup's database connection is released before extraction waits."""
    from ge_api.services import trace_metrics

    events: list[str] = []

    async def locate_agent(_trial):
        """Record the lookup that reopens the session's connection."""
        events.append("locate")

    async def extract(_resolved, _steps):
        """Record extraction and stop."""
        events.append("extract")
        raise _Extracted

    session = _metrics_session()
    session.close = AsyncMock(side_effect=lambda: events.append("close"))
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "r")
    monkeypatch.setattr(trace_metrics, "extract_async", extract)

    with pytest.raises(_Extracted):
        await trace_metrics._project_metrics(
            session,
            uuid4(),
            AsyncMock(
                return_value=(SimpleNamespace(harbor_payload={}), SimpleNamespace())
            ),
            AsyncMock(return_value=_tree(tmp_path, transcript=False)),
            locate_agent,
        )

    assert events[events.index("locate") :] == ["locate", "close", "extract"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "checked", "reads"),
    [("save", False, True), ("save", True, False), ("page", False, False)],
)
async def test_only_a_save_rereads_a_trace_not_checked_for_skill_files(
    tmp_path, monkeypatch, caller, checked, reads
):
    """The start pass fills the check in; a page keeps the values already stored."""
    from ge_api.db.tables import TrialMetricProjection
    from ge_api.services import trace_metrics

    document = {"trace_status": "available", "skills": {}}
    if checked:
        document["skill_reads"] = True
    cached = TrialMetricProjection(
        source_revision="r",
        extractor_version=trace_metrics.EXTRACTOR_VERSION,
        document=document,
    )
    trial = SimpleNamespace(harbor_payload={}, finished_at=None)
    loaded = AsyncMock(return_value=(trial, SimpleNamespace(job_id=uuid4())))
    located = AsyncMock(return_value=_tree(tmp_path, transcript=True))
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "r")
    monkeypatch.setattr(
        trace_metrics, "extract_async", AsyncMock(side_effect=_Extracted)
    )
    for name in ("finished_trial", "authorized_trial"):
        monkeypatch.setattr(trace_metrics, name, loaded)
    for name in ("locate_trial_artifacts", "resolve_trial_artifacts"):
        monkeypatch.setattr(trace_metrics, name, located)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=cached), close=AsyncMock(), info={}
    )
    if caller == "save":
        read = trace_metrics.save_trial_metrics(session, uuid4())
    else:
        read = trace_metrics.read_metrics(session, None, uuid4(), None, None, None)

    if reads:
        with pytest.raises(_Extracted):
            await read
    else:
        assert (await read)["projection"] == document


@pytest.mark.asyncio
async def test_the_start_pass_joins_only_traces_checked_for_skill_files():
    """A stored trace without `skill_reads` joins as no row, which reads as stale; a
    marker or refusal, which holds no trace, still joins."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services import trace_metrics

    async def no_rows():
        """An empty result stream."""
        return
        yield

    session = SimpleNamespace(stream=AsyncMock(return_value=no_rows()))
    await trace_metrics.trials_missing_metrics(session, stored_only=True)
    query = session.stream.await_args.args[0].compile(dialect=postgresql.dialect())
    joined = str(query).split("LEFT OUTER JOIN trial_metric_projections ON")[1]
    keys = [
        query.params[name] for name in re.findall(r"document \? %\((\w+)\)s", joined)
    ]
    assert keys == ["skill_reads", "trace_status"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("absent", "settled"), [(True, True), (False, False)])
async def test_a_trace_whose_files_are_gone_is_not_reread_at_every_start(
    tmp_path, monkeypatch, absent, settled
):
    """Its figures stay, marked as never checked; files that may return are retried."""
    from ge_api.db.tables import TrialMetricProjection
    from ge_api.services import trace_metrics

    stored = {"trace_status": "available", "tools": {"read_file": 1}, "skills": {}}
    cached = TrialMetricProjection(
        source_revision="r",
        extractor_version=trace_metrics.EXTRACTOR_VERSION,
        document=stored,
    )
    job = SimpleNamespace(
        job_id=uuid4(), output_dir=str(tmp_path / "gone" if absent else tmp_path)
    )
    trial = SimpleNamespace(harbor_payload={}, finished_at="2026-12-24")
    store = AsyncMock()
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "r")
    monkeypatch.setattr(trace_metrics, "store_metrics", store)
    monkeypatch.setattr(
        trace_metrics, "finished_trial", AsyncMock(return_value=(trial, job))
    )
    monkeypatch.setattr(
        trace_metrics,
        "locate_trial_artifacts",
        AsyncMock(return_value=_tree(tmp_path, transcript=False)),
    )
    monkeypatch.setattr(
        trace_metrics, "_locate_agent_tree", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        trace_metrics,
        "extract_async",
        AsyncMock(return_value=trace_metrics.MetricsExtraction(None)),
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=cached), close=AsyncMock(), commit=AsyncMock()
    )
    unsaved = []

    await trace_metrics.save_trial_metrics(
        session, uuid4(), unsaved=lambda *read: unsaved.append(read)
    )

    saved = [call.args[3] for call in store.await_args_list]
    assert saved == ([{**stored, "skill_reads": False}] if settled else [])
    assert bool(unsaved) is not settled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["saved", "missing", "changed", "denied", "next_version"]
)
async def test_a_page_reuses_an_old_trace_but_the_saver_still_upgrades_it(
    tmp_path, monkeypatch, outcome
):
    """A viewer reuses compatible counts while the saver checks for new ones."""
    from ge_api.db.tables import TrialMetricProjection
    from ge_api.services import trace_metrics

    trial_id = uuid4()
    old = trace_metrics.compact_trajectory({"steps": [{"source": "agent"}]})
    version = 10
    if outcome == "next_version":
        version = 11
        monkeypatch.setattr(trace_metrics, "EXTRACTOR_VERSION", 12)
        for key in trace_metrics.TTFT_METRIC_KEYS:
            old["metrics"][key] = trace_metrics.measurement(
                400, "the CLI's saved session"
            )
    else:
        del old["skill_reads"]
    cached = TrialMetricProjection(
        trial_id=trial_id, source_revision="r", extractor_version=version, document=old
    )
    trial = SimpleNamespace(harbor_payload={}, finished_at="2026-12-24")
    job = SimpleNamespace(job_id=uuid4(), output_dir=str(tmp_path))
    authorized = AsyncMock(return_value=None if outcome == "denied" else (trial, job))
    monkeypatch.setattr(trace_metrics, "authorized_trial", authorized)
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "r")
    resolve = AsyncMock(return_value=None)
    monkeypatch.setattr(trace_metrics, "resolve_trial_artifacts", resolve)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=cached),
        close=AsyncMock(),
        commit=AsyncMock(),
        info={},
    )
    page = await trace_metrics.read_metrics(session, None, trial_id, None, None, None)
    resolve.assert_not_awaited()
    session.commit.assert_not_awaited()
    if outcome == "denied":
        assert page is None
        session.scalar.assert_not_awaited()
        return
    assert page == {"state": "available", "revision": "r", "projection": old}
    assert cached.extractor_version == version

    fresh = trace_metrics.compact_trajectory({"steps": []})
    monkeypatch.setattr(
        trace_metrics, "finished_trial", AsyncMock(return_value=(trial, job))
    )
    monkeypatch.setattr(
        trace_metrics,
        "locate_trial_artifacts",
        AsyncMock(return_value=_tree(tmp_path, transcript=True)),
    )
    extract = AsyncMock(
        return_value=trace_metrics.MetricsExtraction(
            None if outcome == "missing" else fresh
        )
    )
    monkeypatch.setattr(trace_metrics, "extract_async", extract)
    store = AsyncMock()
    monkeypatch.setattr(trace_metrics, "store_metrics", store)
    if outcome == "changed":
        monkeypatch.setattr(
            trace_metrics, "source_revision", Mock(side_effect=["r", "moved", "moved"])
        )
    result = await trace_metrics.save_trial_metrics(session, trial_id)
    extract.assert_awaited_once()
    if outcome in ("saved", "next_version"):
        store.assert_awaited_once_with(session, trial_id, "r", fresh)
        session.commit.assert_awaited_once()
        cached.extractor_version = trace_metrics.EXTRACTOR_VERSION
        cached.document = fresh
        assert (await trace_metrics.save_trial_metrics(session, trial_id))[
            "projection"
        ] == fresh
        extract.assert_awaited_once()
    else:
        assert result["state"] == ("pending" if outcome == "changed" else "unavailable")
        store.assert_not_awaited()
        session.commit.assert_not_awaited()
