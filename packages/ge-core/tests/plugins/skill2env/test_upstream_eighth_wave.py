"""Fresh review regressions cover recipe spans, private state and cancellation."""

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from ge_core.plugins.skill2env._upstream import batch, buildaudit, generator, tracker


def test_pinning_removes_consumed_from_continuations(tmp_path):
    """Pinned recipes contain no leftover base or stage-name instructions."""
    recipe = tmp_path / "Dockerfile"
    recipe.write_text(
        "FROM "
        + chr(92)
        + "\n python:3.12-slim "
        + chr(92)
        + "\n AS build\nRUN true\nFROM build\n"
    )
    pin = "sha256:" + "a" * 64
    buildaudit.pin_dockerfile_digests(recipe, {"python:3.12-slim": pin})
    assert recipe.read_text().splitlines() == [
        "FROM  python:3.12-slim@" + pin + "  AS build",
        "",
        "",
        "RUN true",
        "FROM build",
    ]


@pytest.mark.parametrize("alias", [False, True])
def test_manifest_fifo_is_refused_without_blocking(tmp_path, alias):
    """An actual FIFO cannot hang the resume reader with or without an alias."""
    fifo = tmp_path / ("outside" if alias else "_corpus_manifest.json")
    os.mkfifo(fifo)
    if alias:
        (tmp_path / "_corpus_manifest.json").symlink_to(fifo)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; "
            "from ge_core.plugins.skill2env._upstream.batch "
            "import _merge_prior_manifest; import sys; "
            "assert _merge_prior_manifest(Path(sys.argv[1]), []) == []",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert result.returncode == 0, result.stderr


def test_manifest_is_bounded_before_json_parsing(tmp_path, monkeypatch):
    """An oversized regular manifest cannot reach the JSON parser."""
    (tmp_path / "_corpus_manifest.json").write_bytes(
        b'{"attempts":[]}' + b" " * (8 * 1024**2)
    )
    loads = json.loads

    def bounded(raw, *args, **kwargs):
        """Refuse an oversized read instead of concealing it with parse failure."""
        assert len(raw) <= 8 * 1024**2
        return loads(raw, *args, **kwargs)

    monkeypatch.setattr(batch.json, "loads", bounded)
    assert batch._merge_prior_manifest(tmp_path, []) == []


@pytest.mark.parametrize("existing", [False, True])
def test_tracker_root_is_private_under_public_umask(tmp_path, existing):
    """New and accepted empty run roots protect every child from other users."""
    root = tmp_path / "run"
    if existing:
        root.mkdir(mode=0o755)
    previous = os.umask(0o022)
    try:
        tracker.RunTracker.create(root, run_id="new", kind="batch", config={}, jobs=[])
    finally:
        os.umask(previous)
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "manifest.json").is_file()


def _runner(tmp_path):
    """Create a native-login runner without starting a container."""
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    return generator.ContainerizedCodexRunner(auth_json=auth, max_parallel_workers=1)


def _invoke(runner, tmp_path):
    """Exercise the actual semaphore and creator launch path."""
    return runner._run_codex(
        workspace=tmp_path,
        prompt="test",
        transcript_path=tmp_path / "trace",
        output_path=tmp_path / "out",
        timeout=1,
        state_dir=tmp_path,
        variant_index=0,
    )


def test_cancelled_waiter_cannot_launch_after_slot_release(tmp_path, monkeypatch):
    """Cancellation remains effective after a queued creator acquires its slot."""
    runner = _runner(tmp_path)
    entered = threading.Event()
    semaphore = threading.BoundedSemaphore(1)
    semaphore.acquire()

    class ObservedSlot:
        """Expose the actual blocked acquire for deterministic cancellation."""

        def __enter__(self):
            """Signal that the creator is waiting before its slot opens."""
            entered.set()
            semaphore.acquire()

        def __exit__(self, *args):
            """Release the slot after the creator returns or is refused."""
            semaphore.release()

    runner._worker_slots = ObservedSlot()
    launched = []

    def launch(**kwargs):
        """Record forbidden execution instead of running a billable model."""
        launched.append(kwargs)
        return "unexpected"

    monkeypatch.setattr(runner, "_execute_codex", launch)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_invoke, runner, tmp_path)
            assert entered.wait(1)
            runner.cancel_all()
            semaphore.release()
            with pytest.raises(generator.GeneratorError, match="cancel"):
                future.result(timeout=2)
        assert launched == []
    finally:
        runner.close()


@pytest.mark.parametrize("cancel_source", ["runner", "tracker"])
def test_cancelled_launch_is_refused_immediately_before_popen(
    tmp_path, monkeypatch, cancel_source
):
    """Cancellation during command preparation cannot escape the final launch fence."""
    runner = _runner(tmp_path)
    state = SimpleNamespace(cancelled=False, job_id_for=lambda *args: None)
    runner.tracker = state
    calls = []

    def prepare():
        """Cancel after the early check, while constructing the Docker command."""
        if cancel_source == "runner":
            runner.cancel_all()
        else:
            state.cancelled = True
        return ["--network", "none"]

    def launch(*args, **kwargs):
        """Record any forbidden process start without running Docker."""
        calls.append(args)
        raise OSError("unexpected launch")

    monkeypatch.setattr(runner, "_creator_network_args", prepare)
    monkeypatch.setattr(generator.subprocess, "Popen", launch)
    try:
        with pytest.raises(generator.GeneratorError, match="cancel"):
            _invoke(runner, tmp_path)
        assert calls == []
    finally:
        runner.close()
