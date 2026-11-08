"""Interrupted recordings reuse only completed work with matching provenance."""

from __future__ import annotations

import json
import platform
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from scripts import coverage_map

FIRST = "cli/tests/test_first.py"
SECOND = "cli/tests/test_second.py"
FIRST_SOURCE = "cli/src/ge_cli/first.py"
SECOND_SOURCE = "cli/src/ge_cli/second.py"
PARTIAL_SOURCE = "cli/src/ge_cli/partial.py"
COMMIT = "a" * 40


def _stub(name: str) -> str:
    """Source text of one empty documented function, standing in for a file's code."""
    return f'def {name}():\n    """Complete a recorder fixture call."""\n    pass\n'


@dataclass
class Recording:
    """Two real file chunks with controlled runner exits and measured calls."""

    destination: Path
    tooling: Path
    files: dict[str, str]
    outcomes: list[list[int]] = field(default_factory=lambda: [[0, 75], [0, 0]])
    attempts: list[list[str]] = field(default_factory=list)
    zero_first: bool = False
    partial_json: bool = False

    def git(self, *args: str, cwd: Path | None = None) -> str:
        """Materialize the requested checkout without invoking Git or dependencies."""
        if args[:2] == ("worktree", "add"):
            tree = Path(args[-2])
            for name, text in self.files.items():
                path = tree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        return COMMIT

    def run(
        self, planned: list[list[str]], budget: Any, args: Any, **kwargs: Any
    ) -> int:
        """Emit real recorder files and the optional runner completion event."""
        tree = kwargs["cwd"]
        environment = kwargs["environment"]
        data = Path(environment["GE_COVERAGE_MAP_DATA"])
        data.mkdir(parents=True, exist_ok=True)
        files = [
            Path(path).relative_to(tree).as_posix()
            for chunk in planned
            for path in chunk
        ]
        attempt = len(self.attempts)
        self.attempts.append(files)
        outcomes = self.outcomes[attempt]
        codes = set()
        for index, chunk in enumerate(planned):
            code = outcomes[index]
            calls = {}
            for name in chunk:
                test = Path(name).relative_to(tree).as_posix()
                source = FIRST_SOURCE if test == FIRST else SECOND_SOURCE
                if code == 75:
                    source = PARTIAL_SOURCE
                if code != 5:
                    calls[test] = (
                        []
                        if self.zero_first and test == FIRST
                        else [str(tree / source)]
                    )
                if code == 1:
                    failures = Path(environment["GE_COVERAGE_MAP_FAILURES"])
                    failures.mkdir(parents=True, exist_ok=True)
                    (failures / f"failed.{attempt}.{index}").write_text(
                        f"{test}::test_red\n"
                    )
            (data / f"calls.{attempt}.{index}.json").write_text(
                "{interrupted"
                if code == 75 and self.partial_json
                else json.dumps(calls)
            )
            if callback := kwargs.get("on_chunk_exit"):
                callback(chunk, code)
            if code not in (0, 1, 5):
                return code
            codes.add(code)
        return 5 if codes == {5} else int(1 in codes)

    def record(self, commit: str = COMMIT) -> int:
        """Exercise the existing recording entry point and its publication boundary."""
        return coverage_map._record_commit(commit, self.destination)

    def published(self) -> dict[str, Any]:
        """Read the observable published artifact without a checkpoint-path contract."""
        return json.loads(self.destination.read_text())


@pytest.fixture
def recording(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Recording:
    """Keep all Git, dependency, host-lock and runner operations inside one fixture."""
    destination = tmp_path / "git" / coverage_map.MAP_NAME
    destination.parent.mkdir()
    destination.write_text(
        json.dumps(
            {
                "version": 1,
                "commit": "b" * 40,
                "recorded": "2026-11-05T00:00:00+00:00",
                "files": {"old.py": [FIRST]},
            }
        )
    )
    tooling = tmp_path / "tooling" / "scripts"
    for relative in (
        "coverage_map.py",
        "lanes/coverage_calls.py",
        "lanes/bounded_suite.py",
        "lanes/rss_budget.py",
        "suite_lock.py",
    ):
        path = tooling / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Recorder fingerprint input: {relative}\n")
    fixture = Recording(
        destination,
        tooling,
        {
            FIRST: _stub("test_first"),
            SECOND: _stub("test_second"),
            FIRST_SOURCE: _stub("first"),
            SECOND_SOURCE: _stub("second"),
            PARTIAL_SOURCE: _stub("partial"),
            "pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-q'\n",
            "uv.lock": "version = 1\n",
        },
    )
    monkeypatch.setattr(coverage_map, "__file__", str(tooling / "coverage_map.py"))
    monkeypatch.setattr(coverage_map, "_git", fixture.git)
    monkeypatch.setattr(coverage_map.subprocess, "run", lambda *args, **kwargs: None)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(coverage_map, "make_gate_temp_dir", lambda *args: str(scratch))
    monkeypatch.setattr(
        coverage_map,
        "acquire_slots",
        lambda count: _Lock(list(range(count))),
    )
    monkeypatch.setattr(coverage_map.bounded_suite, "chunks", _chunks)
    monkeypatch.setattr(coverage_map.bounded_suite, "run", fixture.run)
    return fixture


class _Lock:
    """A recorder slot double that never enters the shared test lane."""

    def __init__(self, indexes: list[int]) -> None:
        """Keep the worker ids the recording would have locked."""
        self.indexes = indexes
        self.inherited: tuple[int, ...] = ()

    def close(self) -> None:
        """Release the deterministic runner double."""


def _chunks(roots: list[str]) -> list[list[str]]:
    """Give each fixture file its own chunk without changing the real runner size."""
    return [
        [str(test)] for root in roots for test in sorted(Path(root).glob("test_*.py"))
    ]


@pytest.mark.parametrize("zero_first", [False, True])
@pytest.mark.parametrize("partial_json", [False, True])
def test_a_resume_reuses_passed_files_without_publishing_partial_work(
    recording: Recording, zero_first: bool, partial_json: bool
) -> None:
    """A killed later chunk preserves the old map and does not repeat passed work."""
    recording.zero_first = zero_first
    recording.partial_json = partial_json
    before = recording.destination.read_bytes()
    assert recording.record() == 75
    assert recording.destination.read_bytes() == before
    assert recording.record() == 0
    assert recording.attempts == [[FIRST, SECOND], [SECOND]]
    expected = {SECOND_SOURCE: [SECOND]}
    if not zero_first:
        expected[FIRST_SOURCE] = [FIRST]
    assert recording.published()["files"] == expected
    assert PARTIAL_SOURCE not in recording.published()["files"]
    assert recording.published()["provenance"]["resumed_tests"] == 1


@pytest.mark.parametrize(
    "changed",
    [
        "commit",
        "os",
        "arch",
        "python",
        "lock",
        "pytest",
        "recorder",
        "plugin",
        "runner",
        "rss",
        "lockcode",
        "addopts",
    ],
)
def test_a_resume_rejects_mismatching_recording_inputs(
    recording: Recording, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    """A matching commit alone cannot validate another runtime or recorder's work."""
    before = recording.destination.read_bytes()
    assert recording.record() == 75
    assert recording.destination.read_bytes() == before
    commit = COMMIT
    if changed == "commit":
        commit = "c" * 40
    elif changed == "os":
        monkeypatch.setattr(platform, "system", lambda: "OtherOS")
    elif changed == "arch":
        monkeypatch.setattr(platform, "machine", lambda: "other-architecture")
    elif changed == "python":
        monkeypatch.setattr(platform, "python_version", lambda: "3.99.1")
    elif changed == "addopts":
        monkeypatch.setenv("PYTEST_ADDOPTS", "-k smoke")
    elif changed in {"lock", "pytest"}:
        name = "uv.lock" if changed == "lock" else "pyproject.toml"
        recording.files[name] += "# Changed fingerprint input.\n"
    else:
        name = {
            "recorder": "coverage_map.py",
            "plugin": "lanes/coverage_calls.py",
            "runner": "lanes/bounded_suite.py",
            "rss": "lanes/rss_budget.py",
            "lockcode": "suite_lock.py",
        }[changed]
        path = recording.tooling / name
        path.write_text(path.read_text() + "# Changed recorder.\n")
    assert recording.record(commit) == 0
    assert recording.attempts == [[FIRST, SECOND], [FIRST, SECOND]]
    assert recording.published()["commit"] == commit
    assert recording.published()["files"] == {
        FIRST_SOURCE: [FIRST],
        SECOND_SOURCE: [SECOND],
    }


def test_damaged_resume_data_reruns_work_instead_of_replacing_the_old_map(
    recording: Recording,
) -> None:
    """Unreadable checkpoint artifacts cannot count as successful measurements."""
    assert recording.record() == 75
    for path in recording.destination.parent.rglob("*"):
        if (
            path.is_file()
            and path != recording.destination
            and not path.name.endswith(".lock")
        ):
            path.write_text("{broken checkpoint")
    assert recording.record() == 0
    assert recording.attempts == [[FIRST, SECOND], [FIRST, SECOND]]
    assert recording.published()["files"] == {
        FIRST_SOURCE: [FIRST],
        SECOND_SOURCE: [SECOND],
    }


def test_failed_chunks_are_retried_but_a_complete_red_recording_still_publishes(
    recording: Recording,
) -> None:
    """An incomplete attempt cannot certify red work; a completed red run still maps."""
    recording.outcomes = [[1, 75], [1, 0]]
    before = recording.destination.read_bytes()
    assert recording.record() == 75
    assert recording.destination.read_bytes() == before
    assert recording.record() == 0
    assert recording.attempts == [[FIRST, SECOND], [FIRST, SECOND]]
    assert recording.published()["files"] == {
        FIRST_SOURCE: [FIRST],
        SECOND_SOURCE: [SECOND],
    }
    failures = coverage_map.load_failures(recording.destination)
    assert failures is not None
    assert failures["failed"] == [f"{FIRST}::test_red"]


def test_no_collected_tests_do_not_certify_a_completed_recording(
    recording: Recording,
) -> None:
    """Exit five leaves the old map and forces both empty chunks to run again."""
    recording.outcomes = [[5, 5], [0, 0]]
    before = recording.destination.read_bytes()
    assert recording.record() == 5
    assert recording.destination.read_bytes() == before
    assert recording.record() == 0
    assert recording.attempts == [[FIRST, SECOND], [FIRST, SECOND]]


def test_a_resume_combines_prior_passes_with_a_final_empty_chunk(
    recording: Recording,
) -> None:
    """A resumed OS-skipped chunk keeps the full run's successful exit semantics."""
    recording.outcomes = [[0, 75], [5, 5]]
    before = recording.destination.read_bytes()
    assert recording.record() == 75
    assert recording.destination.read_bytes() == before
    assert recording.record() == 0
    assert recording.attempts == [[FIRST, SECOND], [SECOND]]
    assert recording.published()["files"] == {FIRST_SOURCE: [FIRST]}


def test_a_complete_recording_with_an_empty_chunk_still_publishes(
    recording: Recording,
) -> None:
    """The resume path keeps ordinary mixed zero/five runner results unchanged."""
    recording.outcomes = [[0, 5]]
    assert recording.record() == 0
    assert recording.published()["files"] == {FIRST_SOURCE: [FIRST]}


def test_new_recordings_publish_a_version_old_consumers_refuse(
    recording: Recording,
) -> None:
    """Provenance cannot be silently discarded by a version-one map consumer."""
    recording.outcomes = [[0, 0]]
    assert recording.record() == 0
    published = recording.published()
    assert published["version"] == 2
    assert published["provenance"]
    assert coverage_map.load(recording.destination) is not None
