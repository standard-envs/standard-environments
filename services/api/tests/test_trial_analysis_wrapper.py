"""The first launch of a trial analysis: snapshot, wrapper build, publish and a
cancelled build, with Harbor, the trial tree and the bundle store mocked."""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from attempt_outcome_backfill_support import _resolved
from trial_analysis_support import (
    REMOTE,
    _materialising,
    _prepare,
    _reading,
    _resolving,
    _rows,
    _session,
)

from ge_api.db.tables import TrialAnalysis
from ge_api.services import trial_analysis
from ge_api.services.trial_analysis import TrialAnalysisRefused
from ge_core.lanes import REMOTE_PHASE_LANES

WRAPPER_DIGEST = "sha256:" + "11" * 32
STORED = "sha256:" + "cd" * 32
OTHER = "sha256:" + "ee" * 32
NAMES = ["agent/trajectory.json", "verifier/reward-details.json"]


def _stub(name: str, **attrs: Any) -> ModuleType:
    """A module of *name* holding *attrs*, to stand where Harbor's would import."""
    module = ModuleType(name)
    module.__dict__.update(attrs)
    return module


def _assembly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    gate: bool = False,
    error: Exception | None = None,
    on_build: Callable[[], None] | None = None,
) -> SimpleNamespace:
    """Stand in for Harbor's assembler, digest and the scrubber; `calls` records each
    build, *gate* holds it on `release`, and *error* is raised after that wait."""
    prompts = tmp_path / "harbor-prompts"
    prompts.mkdir()
    (prompts / "analyze.txt").write_text("analyze the trial")
    built = SimpleNamespace(
        calls=[],
        digested=[],
        rubric_paths=[],
        rubric="loaded-rubric",
        started=threading.Event(),
        release=threading.Event(),
        finished=threading.Event(),
    )

    def assemble(*, trial_dir: Path, dest: Path, **given: Any) -> None:
        """Record the call and the snapshot, wait on the gate, then write a task."""
        # Read with the default encoding, as build_wrapper writes; Python's UTF-8 mode
        # (PEP 540) makes that UTF-8 even under a C locale.
        snapshot = {
            str(path.relative_to(trial_dir)): path.read_text()
            for path in sorted(trial_dir.rglob("*"))
            if path.is_file()
        }
        built.calls.append({"trial_dir": trial_dir, "dest": dest, "snapshot": snapshot})
        built.calls[-1].update(given)
        built.started.set()
        if on_build is not None:
            on_build()
        if gate:
            built.release.wait(5)
        built.finished.set()
        if error is not None:
            raise error
        dest.mkdir(parents=True)
        (dest / "task.toml").write_text("task")

    monkeypatch.setitem(
        sys.modules,
        "harbor.analyze.analyzer",
        _stub(
            "harbor.analyze.analyzer",
            DEFAULT_RUBRIC_PATH=Path("rubric.toml"),
            PROMPTS_DIR=prompts,
            assemble_analyze_task=assemble,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "harbor.analyze.models",
        _stub(
            "harbor.analyze.models",
            load_rubric=lambda path: built.rubric_paths.append(path) or built.rubric,
            build_analyze_response_model=lambda rubric: SimpleNamespace(
                model_json_schema=lambda: {"built_for": rubric}
            ),
        ),
    )
    monkeypatch.setattr(
        trial_analysis,
        "harbor_content_digest",
        lambda path: built.digested.append(path) or WRAPPER_DIGEST,
    )
    monkeypatch.setattr(
        trial_analysis, "scrub", lambda text: text.replace("SECRET", "[redacted]")
    )
    return built


def _storage() -> SimpleNamespace:
    """A bundle store whose layered upload answers with the digest `STORED`."""
    stored = SimpleNamespace(digest=STORED)
    return SimpleNamespace(put_dir_layered=AsyncMock(return_value=stored))


def _first_launch(
    monkeypatch: pytest.MonkeyPatch, **rows_kwargs: Any
) -> SimpleNamespace:
    """A first launch's rows, whose source trial resolves and reads with a stored
    trajectory and no reward details, and whose bundle download is mocked."""
    rows = _rows(**rows_kwargs)
    _resolving(monkeypatch, _resolved())
    asked = _reading(
        monkeypatch, found={NAMES[0]: SimpleNamespace(text="ran with SECRET key")}
    )
    rows.asked = asked
    rows.materialise = _materialising(monkeypatch)
    return rows


@pytest.mark.parametrize("task_root", [None, Path("launch")])
async def test_a_local_first_launch_publishes_the_wrapper_and_downloads_it(
    monkeypatch, tmp_path, task_root
) -> None:
    """The scrubbed snapshot builds a wrapper whose digest is recorded and whose
    uploaded bundle is the job's task; a local lane gets the path once downloaded."""
    bundles = tmp_path / "bundles"
    built = _assembly(monkeypatch, tmp_path)
    # What a start printed (`_ge_start`) is its task author's, never the analyst's.
    payload = {"note": "SECRET", "café": 1, "_ge_start": {"missing_files": ["/a"]}}
    rows = _first_launch(monkeypatch, harbor_payload=payload)
    storage, session = _storage(), _session(rows)
    task_root = task_root and tmp_path / task_root

    wrapper = await _prepare(
        rows,
        session=session,
        bundle_root=bundles,
        storage=storage,
        task_bundle_root=task_root,
    )

    expected = bundles / f"analysis-{rows.job.job_id}"
    assert wrapper == expected
    [call] = built.calls
    assert call["trial_dir"] == bundles / f"analysis-source-{rows.job.job_id}"
    assert (call["task_dir"], call["dest"]) == (None, expected)
    assert (call["rubric"], call["template"]) == (built.rubric, "analyze the trial")
    assert built.rubric_paths == [Path("rubric.toml")]
    assert call["output_schema"] == {"built_for": built.rubric}
    assert call["snapshot"] == {
        "trial.log": "retained scrubbed trial snapshot\n",
        "result.json": '{\n  "note": "[redacted]",\n  "café": 1\n}',
        NAMES[0]: "ran with [redacted] key",
    }
    assert rows.asked == NAMES
    assert built.digested == [expected]
    assert rows.analysis.wrapper_digest == WRAPPER_DIGEST
    storage.put_dir_layered.assert_awaited_once_with(expected)
    assert rows.analysis.bundle_digest == STORED
    assert rows.job.harbor_job_config == {
        "jobs": [],
        "tasks": [{"path": f"cas:{STORED}"}],
    }
    rows.materialise.assert_awaited_once_with(storage, STORED, task_root or bundles)
    session.flush.assert_awaited_once()


async def test_a_first_launch_without_storage_keeps_the_wrapper_local(
    monkeypatch, tmp_path
) -> None:
    """With no bundle store the wrapper stays where it was built: its digest is
    recorded, no bundle is saved and the job's task is untouched."""
    bundles = tmp_path / "bundles"
    built = _assembly(monkeypatch, tmp_path)
    rows = _first_launch(monkeypatch)
    session = _session(rows)

    wrapper = await _prepare(rows, session=session, bundle_root=bundles)

    assert wrapper == bundles / f"analysis-{rows.job.job_id}"
    assert built.digested == [wrapper]
    assert rows.analysis.wrapper_digest == WRAPPER_DIGEST
    assert rows.analysis.bundle_digest is None
    assert rows.job.harbor_job_config == {"jobs": []}
    rows.materialise.assert_not_awaited()
    session.flush.assert_awaited_once()


@pytest.mark.parametrize("lane", sorted(REMOTE_PHASE_LANES))
async def test_a_remote_first_launch_publishes_a_scratch_wrapper_then_removes_it(
    monkeypatch, tmp_path, lane
) -> None:
    """A remote lane builds under a scratch directory of the bundle root, uploads
    that wrapper, downloads nothing, returns no path, and leaves no scratch behind."""
    bundles = tmp_path / "bundles"
    _assembly(monkeypatch, tmp_path)
    rows = _first_launch(monkeypatch, environment=lane)
    published: list[tuple[Path, bool]] = []
    storage = _storage()

    async def put(path: Path) -> SimpleNamespace:
        """Record the uploaded wrapper and whether it existed at that moment."""
        published.append((path, (path / "task.toml").is_file()))
        return SimpleNamespace(digest=STORED)

    storage.put_dir_layered.side_effect = put

    result = await _prepare(rows, bundle_root=bundles, storage=storage)

    [(path, existed)] = published
    assert result is None
    assert existed
    assert path.name == f"analysis-{rows.job.job_id}"
    assert path.parent.parent == bundles
    assert path.parent.name.startswith("analysis-")
    assert list(bundles.iterdir()) == []
    assert rows.job.harbor_job_config["tasks"] == [{"path": f"cas:{STORED}"}]
    rows.materialise.assert_not_awaited()


async def test_a_failed_build_reaches_the_caller_and_leaves_no_scratch_tree(
    monkeypatch, tmp_path
) -> None:
    """An assembler failure propagates, nothing is uploaded or recorded, and the
    remote scratch directory is removed."""
    bundles = tmp_path / "bundles"
    _assembly(monkeypatch, tmp_path, error=RuntimeError("assembler failed"))
    rows = _first_launch(monkeypatch, environment=REMOTE)
    storage = _storage()

    with pytest.raises(RuntimeError, match="assembler failed"):
        await _prepare(rows, bundle_root=bundles, storage=storage)

    storage.put_dir_layered.assert_not_awaited()
    assert rows.analysis.wrapper_digest is None
    assert list(bundles.iterdir()) == []


@pytest.mark.parametrize(
    ("held", "refused"),
    [
        pytest.param(None, False, id="first-build"),
        pytest.param(WRAPPER_DIGEST, False, id="same-wrapper"),
        pytest.param(OTHER, True, id="different-wrapper"),
    ],
)
async def test_a_relaunch_must_rebuild_the_wrapper_it_recorded(
    monkeypatch, tmp_path, held, refused
) -> None:
    """A recorded wrapper digest is kept when the rebuild matches it and refuses the
    launch, before anything is uploaded, when it does not."""
    _assembly(monkeypatch, tmp_path)
    rows = _first_launch(monkeypatch)
    rows.analysis.wrapper_digest = held
    storage = _storage()

    if refused:
        with pytest.raises(TrialAnalysisRefused, match="wrapper changed between"):
            await _prepare(rows, bundle_root=tmp_path / "bundles", storage=storage)
        storage.put_dir_layered.assert_not_awaited()
        assert rows.analysis.wrapper_digest == held
    else:
        await _prepare(rows, bundle_root=tmp_path / "bundles", storage=storage)
        assert rows.analysis.wrapper_digest == WRAPPER_DIGEST


async def test_an_analysis_lost_while_building_is_refused(
    monkeypatch, tmp_path
) -> None:
    """If the analysis row is gone once the wrapper is built, the launch is refused
    and nothing is uploaded."""
    rows = _first_launch(monkeypatch)
    session = _session(rows)
    _assembly(monkeypatch, tmp_path, on_build=session.held[TrialAnalysis].clear)
    storage = _storage()

    with pytest.raises(TrialAnalysisRefused, match="lost its source association"):
        await _prepare(
            rows, session=session, bundle_root=tmp_path / "bundles", storage=storage
        )

    storage.put_dir_layered.assert_not_awaited()


@pytest.mark.parametrize(
    ("cancels", "error"),
    [
        pytest.param(1, None, id="once"),
        pytest.param(2, None, id="again-while-waiting"),
        pytest.param(1, RuntimeError("late failure"), id="build-fails-meanwhile"),
    ],
)
async def test_a_cancelled_launch_waits_for_its_build_before_it_ends(
    monkeypatch, tmp_path, cancels, error
) -> None:
    """A launch cancelled mid-build, even twice or with the build failing, ends only
    after the build thread has finished, and records and uploads nothing."""
    # The 5 s waits only bound a failing run; the gate holds the build until released,
    # so a passing run never waits on them.
    built = _assembly(monkeypatch, tmp_path, gate=True, error=error)
    rows = _first_launch(monkeypatch)
    storage = _storage()
    launch = asyncio.create_task(
        _prepare(rows, bundle_root=tmp_path / "bundles", storage=storage)
    )
    assert await asyncio.to_thread(built.started.wait, 5)

    for _ in range(cancels):
        launch.cancel()
        await asyncio.sleep(0)
    assert not built.finished.is_set()
    assert not launch.done()
    built.release.set()

    with pytest.raises(asyncio.CancelledError):
        await launch

    assert built.finished.is_set()
    storage.put_dir_layered.assert_not_awaited()
    assert rows.analysis.wrapper_digest is None


async def test_a_cancelled_remote_launch_keeps_its_scratch_tree_until_the_build_ends(
    monkeypatch, tmp_path
) -> None:
    """A remote launch cancelled mid-build leaves its scratch tree in place while the
    build runs and removes it once the build has finished."""
    built = _assembly(monkeypatch, tmp_path, gate=True)
    rows = _first_launch(monkeypatch, environment=REMOTE)
    bundles = tmp_path / "bundles"
    launch = asyncio.create_task(
        _prepare(rows, bundle_root=bundles, storage=_storage())
    )
    assert await asyncio.to_thread(built.started.wait, 5)

    launch.cancel()
    await asyncio.sleep(0)
    assert not built.finished.is_set()
    assert list(bundles.glob("analysis-*"))
    built.release.set()

    with pytest.raises(asyncio.CancelledError):
        await launch

    assert built.finished.is_set()
    assert not list(bundles.glob("analysis-*"))


async def test_prepare_trial_analysis_queues_source_reads_on_projection_slots(
    monkeypatch, tmp_path
) -> None:
    """STA-1583: `prepare_trial_analysis` waits on PROJECTION_SLOTS before reading."""
    from ge_api.services import transcript_projection

    slots = asyncio.Semaphore(0)
    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", slots)
    bundles = tmp_path / "bundles"
    _assembly(monkeypatch, tmp_path)
    rows = _first_launch(monkeypatch)
    _resolving(monkeypatch, _resolved(stored=False))
    read_called = False
    real_read = trial_analysis.read_artifact

    def tracking_read(tree, name):
        """Record when `read_artifact` runs and return the stub artifact."""
        nonlocal read_called
        read_called = True
        return real_read(tree, name)

    monkeypatch.setattr(trial_analysis, "read_artifact", tracking_read)
    release_db = AsyncMock()
    task = asyncio.create_task(
        _prepare(rows, bundle_root=bundles, before_recovery=release_db)
    )
    await asyncio.sleep(0.02)
    assert not task.done()
    assert not read_called
    release_db.assert_awaited_once()

    slots.release()
    wrapper = await task
    assert read_called
    assert wrapper == bundles / f"analysis-{rows.job.job_id}"
    assert rows.analysis.wrapper_digest == WRAPPER_DIGEST
