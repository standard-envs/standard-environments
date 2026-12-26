"""Empty stored trajectories stay unavailable without reopening the tree."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.db.tables import TrialMetricProjection
from ge_api.services import trace_metrics as metrics
from ge_api.services.run_outputs import JobOutputReference, LaneOutputUnavailable
from ge_api.services.trial_artifacts import open_job_trial
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest
from ge_core.ports.identity import Principal, Role
from ge_core.storage_stream import CorruptObject


@pytest.fixture
async def trace(monkeypatch, tmp_path):
    """Serve verified manifests to sessions sharing committed projections."""
    store = LocalFileStorage(tmp_path)
    now = datetime.now(UTC)
    trial = SimpleNamespace(
        trial_id=uuid4(),
        trial_name="trial",
        agent_name="codex",
        artifacts_digest=None,
        finished_at=now,
        harbor_payload={},
    )
    phase = SimpleNamespace(phase="grader", output_digest=None)
    job = SimpleNamespace(
        job_id=uuid4(),
        output_dir="/unmounted",
        finished_at=now,
        purged_at=None,
        provider_phases=[phase],
        external_ref=None,
        harbor_job_config={},
    )
    load = AsyncMock(return_value=(trial, job))
    agent = AsyncMock(return_value=None)
    state = SimpleNamespace(
        trial=trial, job=job, cached=None, commits=0, load=load, agent=agent
    )

    async def ship(files):
        """Record the digest of a shipped tree with these trial files."""
        entries = []
        for path, data in sorted({"result.json": b"{}", **files}.items()):
            blob = await store.put_bytes(data)
            entries.append(
                LayerEntry(f"trial/{path}", blob.digest, len(data), mode=420)
            )
        phase.output_digest = (
            await store.put_bytes(encode_layer_manifest(entries))
        ).digest

    async def resolve(*args, **kwargs):
        """Use the same manifest verification as a cold read."""
        return await open_job_trial(
            JobOutputReference(None, store, phase.output_digest),
            trial_id=trial.trial_id,
            trial_name=trial.trial_name,
            agent_name=trial.agent_name,
        )

    async def read(*, save=False, unsaved=None, rowcount=1):
        """Commit issued upserts to the next request's simulated database."""
        session = AsyncMock()
        session.info = {}
        session.scalar.return_value = state.cached
        session.execute.return_value = SimpleNamespace(rowcount=rowcount)

        async def commit():
            """Publish the row only when the reader commits."""
            if not rowcount:
                return
            values = session.execute.await_args.args[0].compile().params
            state.cached = TrialMetricProjection(
                **{
                    c.name: values[c.name]
                    for c in TrialMetricProjection.__table__.columns
                }
            )
            state.commits += 1

        session.commit.side_effect = commit
        if save:
            return await metrics.save_trial_metrics(
                session, trial.trial_id, unsaved=unsaved
            )
        return await metrics.read_metrics(
            session,
            Principal(user_id="viewer", role=Role.ADMIN),
            trial.trial_id,
            store,
            store,
            AsyncMock(),
        )

    monkeypatch.setattr(metrics, "authorized_trial", load)
    monkeypatch.setattr(metrics, "finished_trial", load)
    monkeypatch.setattr(metrics, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(metrics, "locate_trial_artifacts", resolve)
    monkeypatch.setattr(metrics, "_locate_agent_tree", agent)
    state.opens = AsyncMock(wraps=store.get_prefix)
    monkeypatch.setattr(store, "get_prefix", state.opens)
    state.store = store
    state.read = read
    state.ship = ship
    await ship({})
    return state


@pytest.mark.parametrize("save", [False, True])
@pytest.mark.parametrize(
    "case", ["absent", "empty_object", "steps", "malformed_and_missing", "snapshot"]
)
async def test_finished_empty_tree_is_read_once(trace, save, case):
    """A viewer and saver share the marker without turning absence into a score."""
    if case == "empty_object":
        await trace.ship({"agent/trajectory.json": b"{}"})
    if case in ("steps", "malformed_and_missing"):
        trace.trial.harbor_payload = {
            "step_results": [{"step_name": "a"}, {"step_name": "b"}]
        }
        if case == "malformed_and_missing":
            await trace.ship({"steps/a/agent/trajectory.json": b"bad"})
    if case == "snapshot":
        trace.job.output_dir = "cas:" + trace.job.provider_phases[0].output_digest
        trace.job.provider_phases = []
    first = await trace.read(save=save)
    assert first == {"state": "unavailable", "revision": first["revision"]}
    assert await trace.read(save=not save) == first
    assert await trace.read() == first
    assert trace.opens.await_count == 1
    assert trace.commits == 1
    assert (
        metrics.current_projection(trace.cached, first["revision"], allow_prior=True)
        is None
    )
    trace.load.return_value = None
    assert await trace.read() is None


@pytest.mark.parametrize("change", ["digest", "version", "phase"])
async def test_empty_read_follows_source_and_version(trace, monkeypatch, change):
    """A phase replacement can restore a trace even with unchanged revision fields."""
    first = await trace.read()
    assert trace.commits == 1
    if change == "digest":
        trace.trial.artifacts_digest = digest_bytes(b"other")
    elif change == "version":
        monkeypatch.setattr(metrics, "EXTRACTOR_VERSION", metrics.EXTRACTOR_VERSION + 1)
    else:
        await trace.ship({"agent/trajectory.json": b'{"steps":[]}'})
    fresh = await trace.read()
    if change == "phase":
        assert fresh["revision"] == first["revision"]
        assert fresh["projection"]["metrics"]["steps"]["value"] == 0
    else:
        assert fresh["state"] == "unavailable"
    assert await trace.read() == fresh
    assert trace.opens.await_count == 2
    assert trace.commits == 2


@pytest.mark.parametrize(
    "case",
    ["unfinished", "running_job", "private", "missing_agent", "denied", "changed"],
)
async def test_unsettled_or_withheld_tree_can_recover(trace, case):
    """A finished-looking empty tree is insufficient if its source was not final."""
    if case == "unfinished":
        trace.trial.finished_at = None
    if case == "running_job":
        trace.job.finished_at = None
    if case == "private":
        trace.job.harbor_job_config = {
            "_cli_evidence_projection": {
                "policy": "numeric-grading-v1",
                "private_snapshot_digest": digest_bytes(b"private"),
            }
        }
    if case == "missing_agent":
        trace.trial.harbor_payload = {
            "config": {"source_trial": {"path": "/jobs/earlier"}}
        }
        trace.job.provider_phases.append(
            SimpleNamespace(phase="agent", output_digest=digest_bytes(b"agent"))
        )
    if case == "denied":
        trace.load.side_effect = [(trace.trial, trace.job), None]
    if case == "changed":
        other = SimpleNamespace(**vars(trace.trial))
        other.artifacts_digest = digest_bytes(b"changed")
        trace.load.side_effect = [(trace.trial, trace.job), (other, trace.job)]
    result = await trace.read()
    if case == "denied":
        assert result is None
    else:
        assert result["state"] == ("pending" if case == "changed" else "unavailable")
    assert trace.commits == 0


@pytest.mark.parametrize(
    "fault", [FileNotFoundError(), CorruptObject("mismatch"), RuntimeError("offline")]
)
async def test_unreadable_blob_is_retried(trace, monkeypatch, fault):
    """Storage repair under the same digest must bring back measured figures."""
    await trace.ship({"agent/trajectory.json": b'{"steps":[]}'})
    with monkeypatch.context() as patch:

        def broken(*args, **kwargs):
            """Fail reading the bytes listed by an intact manifest."""
            raise fault

        patch.setattr(
            trace.store, "open_reader", Mock(return_value=Mock(readinto=broken))
        )
        if isinstance(fault, RuntimeError):
            with pytest.raises(LaneOutputUnavailable):
                await trace.read()
        else:
            assert (await trace.read())["state"] == "unavailable"
    assert trace.commits == 0
    assert (await trace.read())["projection"]["metrics"]["steps"]["value"] == 0


async def test_manifest_outage_does_not_settle_empty_result(trace):
    """Failure opening a stored tree cannot stand in for a verified absence."""
    trace.opens.side_effect = OSError("offline")
    with pytest.raises(LaneOutputUnavailable):
        await trace.read()
    assert trace.commits == 0
    trace.opens.side_effect = None
    assert (await trace.read())["state"] == "unavailable"
    assert trace.commits == 1


async def test_saver_keeps_compatible_counts_on_empty_tree(trace):
    """The worker must not replace an earlier complete reading with absence."""
    old = metrics.compact_trajectory({"steps": [{"source": "agent"}]})
    trace.cached = TrialMetricProjection(
        trial_id=trace.trial.trial_id,
        source_revision=metrics.source_revision(trace.trial, trace.job),
        extractor_version=metrics.EXTRACTOR_VERSION - 1,
        document=old,
    )
    assert (await trace.read(save=True))["state"] == "unavailable"
    assert trace.commits == 0
    assert (await trace.read())["projection"]["metrics"]["steps"]["value"] == 1


async def test_unreadable_native_fallback_can_recover(trace, monkeypatch):
    """Missing step files need not mean the root's native log is empty."""
    from ge_api.services import trial_artifacts

    fixture = Path(__file__).parents[3] / "packages/ge-core/tests/fixtures"
    trace.trial.agent_name = "goose"
    await trace.ship(
        {
            "steps/a/result.json": b"{}",
            "agent/goose.txt": (fixture / "goose-1.49-stream.jsonl").read_bytes(),
            "agent/trajectory.json": b'{"steps":[{"source":"agent","message":"x"}]}',
        }
    )
    with monkeypatch.context() as patch:
        patch.setattr(trial_artifacts, "_fold_stream", Mock(side_effect=OSError()))
        assert (await trace.read())["state"] == "unavailable"
    assert trace.commits == 0
    assert (await trace.read())["projection"]["metrics"]["steps"]["value"] > 2


@pytest.mark.parametrize("filtered", [False, True])
async def test_regrade_reopens_a_replaced_agent_tree(trace, monkeypatch, filtered):
    """An empty fallback settles until a replacement supplies a trajectory."""
    trace.trial.harbor_payload = {"config": {"source_trial": {"path": "/jobs/agent"}}}
    phase = SimpleNamespace(phase="agent", output_digest=None)
    trace.job.provider_phases.append(phase)

    async def supply(files):
        """Locate the regraded source folder in a separate stored tree."""
        entries = []
        for name, data in files.items():
            leaf = await trace.store.put_bytes(data)
            entries.append(
                LayerEntry("agent/" + name, leaf.digest, len(data), mode=420)
            )
        phase.output_digest = (
            await trace.store.put_bytes(encode_layer_manifest(entries))
        ).digest
        trace.agent.return_value = await open_job_trial(
            JobOutputReference(None, trace.store, phase.output_digest),
            trial_id=trace.trial.trial_id,
            trial_name="agent",
            agent_name="codex",
        )

    await supply({"result.json": b"{}"})
    first = await trace.read()
    assert first["state"] == "unavailable"
    assert await trace.read() == first
    assert trace.agent.await_count == 1
    await supply({"agent/trajectory.json": b'{"steps":[]}'})
    if filtered:
        from ge_api.services import trial_artifacts

        with monkeypatch.context() as patch:
            patch.setattr(trial_artifacts, "MAX_SOURCE_BYTES", 8)
            assert (await trace.read())["state"] == "unavailable"
        assert trace.commits == 1
    assert (await trace.read())["projection"]["metrics"]["steps"]["value"] == 0


async def test_partial_steps_are_not_empty(trace):
    """Keep partial coverage available to the reader without settling it."""
    trace.trial.harbor_payload = {
        "step_results": [{"step_name": "a"}, {"step_name": "b"}]
    }
    await trace.ship({"steps/a/agent/trajectory.json": b'{"steps":[]}'})
    result = await trace.read()
    assert result["state"] == "available"
    steps = result["projection"]["metrics"]["steps"]
    assert (steps["value"], steps["covered"], steps["eligible"]) == (None, 1, 2)
    assert trace.commits == 0


@pytest.mark.parametrize(
    "harness,step", [("codex", False), ("terminus-2", False), ("codex", True)]
)
async def test_filtered_manifest_entry_is_not_absent(trace, monkeypatch, harness, step):
    """A later reader can open the same stored bytes after its limit changes."""
    from ge_api.services import trial_artifacts

    trace.trial.agent_name = harness
    if step:
        trace.trial.harbor_payload = {"step_results": [{"step_name": "a"}]}
    name = "steps/a/agent/trajectory.json" if step else "agent/trajectory.json"
    await trace.ship({name: b'{"steps":[]}'})
    with monkeypatch.context() as patch:
        patch.setattr(trial_artifacts, "MAX_SOURCE_BYTES", 8)
        assert (await trace.read())["state"] == "unavailable"
    assert trace.commits == 0
    assert (await trace.read())["projection"]["metrics"]["steps"]["value"] == 0


async def test_guarded_marker_miss_reports_unsaved(trace):
    """A lost write cannot silence the worker's report of an unsaved read."""
    report = Mock()
    result = await trace.read(save=True, unsaved=report, rowcount=0)
    assert result["state"] == "unavailable"
    report.assert_called_once_with(trace.job.job_id, "stored")
