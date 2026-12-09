"""R8: verifier rotation failures are bounded at Harbor's verification hook."""

from __future__ import annotations

import errno
import json
import os
import stat
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from harbor.job import Job
from harbor.models.job.config import RetryConfig
from harbor.models.job.lock import TrialLock
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.trial.hooks import TrialEvent, TrialHookEvent
from harbor.trial.queue import TrialQueue

import ge_core.harbor_plugin_shim as shim

FIXTURE_TRIAL = (
    Path(__file__).parent
    / "data/harbor_criterion_judged_v1/recovery/task-recovery__Lp7bgke"
)
ROTATE_ORIGINAL = "rename_original_to_quarantine"
INSTALL_REPLACEMENT = "rename_replacement_to_verifier"
ROLLBACK_ORIGINAL = "rename_quarantine_to_verifier"
ISOLATION_EXCEPTION = "EvidenceIsolationUnavailable"


@pytest.fixture(autouse=True)
def _prove_agent_session_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """R8 starts after the provider has proved the agent session absent."""
    monkeypatch.setattr(
        shim._FilesystemOps,  # noqa: SLF001 - the proof packet's private seam
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )


class _HookJob:
    """Minimal Job instance using Harbor 0.28's hook registration method."""

    add_hook = Job.add_hook
    on_verification_started = Job.on_verification_started
    on_trial_cancelled = Job.on_trial_cancelled

    def __init__(self) -> None:
        retry = RetryConfig(max_retries=1)
        self.config = SimpleNamespace(retry=retry)
        self._trial_queue = TrialQueue(n_concurrent=1, retry_config=retry)

    @property
    def verification_callbacks(self) -> list[Any]:
        return self._trial_queue._hooks[TrialEvent.VERIFICATION_START]

    def would_retry(self, exception_type: str) -> bool:
        """Return Harbor's configured retry classification."""
        return self.config.retry.is_retryable(exception_type)


class _RenameScript:
    """Once-consumed outcomes around the shim module's existing os.rename seam."""

    def __init__(
        self,
        real_rename: Any,
        *,
        verifier_dir: Path,
        harbor_output: Path,
        state_path: Path,
        rollback_fails: bool,
    ) -> None:
        self._real_rename = real_rename
        self._verifier_dir = verifier_dir
        self._harbor_output = harbor_output
        self._state_path = state_path
        self.operation_counts: Counter[str] = Counter()
        self.consumed_counts: Counter[str] = Counter()
        self.paths: dict[str, tuple[Path, Path]] = {}
        self.replacement_was_precreated = False
        self.path_contract_holds = True
        self._outcomes: dict[str, list[OSError | None]] = {
            ROTATE_ORIGINAL: [None],
            INSTALL_REPLACEMENT: [
                OSError(errno.ENOSPC, "scripted replacement installation failure")
            ],
            ROLLBACK_ORIGINAL: [
                OSError(errno.EROFS, "scripted rollback failure")
                if rollback_fails
                else None
            ],
        }

    def __call__(
        self, source: Any, destination: Any, *args: Any, **kwargs: Any
    ) -> None:
        call_number = sum(self.operation_counts.values())
        operation = (
            ROTATE_ORIGINAL,
            INSTALL_REPLACEMENT,
            ROLLBACK_ORIGINAL,
        )[min(call_number, 2)]
        source_path = Path(os.fsdecode(source))
        destination_path = Path(os.fsdecode(destination))
        self.operation_counts[operation] += 1
        self.paths[operation] = (source_path, destination_path)

        if operation == ROTATE_ORIGINAL:
            self.path_contract_holds &= source_path == self._verifier_dir
            self.path_contract_holds &= not destination_path.is_relative_to(
                self._harbor_output
            )
            self.path_contract_holds &= destination_path.parent == self._state_path
        elif operation == INSTALL_REPLACEMENT:
            rotated_to = self.paths[ROTATE_ORIGINAL][1]
            self.replacement_was_precreated = source_path.is_dir()
            self.path_contract_holds &= destination_path == self._verifier_dir
            self.path_contract_holds &= source_path != rotated_to
            self.path_contract_holds &= source_path.parent == self._state_path
        else:
            rotated_to = self.paths[ROTATE_ORIGINAL][1]
            self.path_contract_holds &= source_path == rotated_to
            self.path_contract_holds &= destination_path == self._verifier_dir

        scripted = self._outcomes[operation]
        if not scripted:
            raise AssertionError(f"rename operation repeated: {operation}")
        outcome = scripted.pop(0)
        self.consumed_counts[operation] += 1
        if outcome is not None:
            raise outcome
        self._real_rename(source, destination, *args, **kwargs)

    def remaining(self, operation: str) -> int:
        return len(self._outcomes[operation])


def _private_plugin_state(path: Path) -> None:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    private_state = path / "hmac.key"
    private_state.write_bytes(bytes(range(32)))
    private_state.chmod(0o600)
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE(private_state.stat().st_mode) == 0o600


def _verification_event(
    harbor_output: Path,
    *,
    trial_name: str | None = None,
    trial_id: UUID | None = None,
) -> tuple[TrialHookEvent, Path, bytes]:
    config = TrialConfig.model_validate_json(
        (FIXTURE_TRIAL / "config.json").read_text()
    )
    config = config.model_copy(
        update={
            "trials_dir": harbor_output,
            "trial_name": trial_name or config.trial_name,
        }
    )
    lock = TrialLock.model_validate_json((FIXTURE_TRIAL / "lock.json").read_text())
    result = TrialResult.model_validate_json(
        (FIXTURE_TRIAL / "result.json").read_text()
    ).model_copy(
        update={
            "id": trial_id or UUID("a9e01a64-2a77-4c5d-b1ae-f66346978e7e"),
            "trial_name": config.trial_name,
            "verifier": None,
            "verifier_result": None,
            "exception_info": None,
            "finished_at": None,
        }
    )
    trial_dir = harbor_output / config.trial_name
    verifier_dir = trial_dir / "verifier"
    verifier_dir.mkdir(parents=True)
    agent_bytes = b'[{"criterion_id":"agent-forged","score":1.0}]\n'
    (verifier_dir / "reward-details.json").write_bytes(agent_bytes)
    (verifier_dir / "agent-mounted-marker").write_bytes(b"original-verifier\n")

    event = TrialHookEvent(
        event=TrialEvent.VERIFICATION_START,
        task_name=result.task_name,
        config=config,
        result=result,
        lock=lock,
    )
    assert event.lock.environment.type == "docker"
    assert event.lock.verifier.environment_mode == "separate"
    assert trial_dir in [path for path in harbor_output.iterdir() if path.is_dir()]
    return event, verifier_dir, agent_bytes


def _allocated_bytes(path: Path | None) -> int | None:
    if path is None or not path.exists():
        return None
    entries = [path, *path.rglob("*")]
    return sum(entry.lstat().st_blocks * 512 for entry in entries)


def _fixed_reason(state_path: Path) -> str | None:
    reason_codes = {"verifier_isolation_unproven", "isolation_unavailable"}

    def recorded_reason(value: object) -> str | None:
        if isinstance(value, dict):
            reason = value.get("reason")
            if reason in reason_codes:
                return reason
            for child in value.values():
                if found := recorded_reason(child):
                    return found
        elif isinstance(value, list):
            for child in value:
                if found := recorded_reason(child):
                    return found
        return None

    for path in state_path.rglob("*"):
        if not path.is_file():
            continue
        payload = path.read_bytes()
        candidates = [payload, *payload.splitlines()]
        for candidate in candidates:
            try:
                value = json.loads(candidate)
            except (UnicodeError, json.JSONDecodeError):
                continue
            if reason := recorded_reason(value):
                return reason
    return None


def _status_is_private_and_value_free(
    state_path: Path, trial_id: UUID, reason: str
) -> bool:
    path = state_path / f"isolation-status-{trial_id}.json"
    try:
        value = json.loads(path.read_bytes())
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if value != {"authority": "invalid", "reason": reason}:
        return False
    metadata = path.lstat()
    return (
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == os.geteuid()
        and metadata.st_nlink == 1
        and stat.S_IMODE(metadata.st_mode) == 0o600
    )


async def test_r8_two_normal_trials_retain_disjoint_quarantines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    trial_inputs = (
        ("user-controlled-alpha", UUID("11111111-2222-4333-8444-555555555555")),
        ("user-controlled-beta", UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")),
    )
    events = [
        _verification_event(
            harbor_output,
            trial_name=trial_name,
            trial_id=trial_id,
        )
        for trial_name, trial_id in trial_inputs
    ]
    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks
    real_rename = shim.os.rename
    rename_paths: list[tuple[Path, Path]] = []

    def traced_rename(source: Any, destination: Any) -> None:
        rename_paths.append((Path(source), Path(destination)))
        real_rename(source, destination)

    monkeypatch.setattr(shim.os, "rename", traced_rename)
    for event, verifier_dir, agent_bytes in events:
        await callback(event)
        canonical_id = str(event.trial_id)
        quarantine = state_path / f"verifier-quarantine-{canonical_id}"
        assert list(verifier_dir.iterdir()) == []
        assert (quarantine / "reward-details.json").read_bytes() == agent_bytes
        assert not (state_path / f"verifier-replacement-{canonical_id}").exists()
        assert not (state_path / f"isolation-status-{canonical_id}.json").exists()

    await plugin.on_job_end(None)

    assert rename_paths == [
        path_pair
        for trial_name, trial_id in trial_inputs
        for path_pair in (
            (
                harbor_output / trial_name / "verifier",
                state_path / f"verifier-quarantine-{trial_id}",
            ),
            (
                state_path / f"verifier-replacement-{trial_id}",
                harbor_output / trial_name / "verifier",
            ),
        )
    ]


async def test_r8_two_trials_use_disjoint_uuid_derived_rotation_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    trial_inputs = (
        ("user-controlled-alpha", UUID("11111111-2222-4333-8444-555555555555")),
        ("user-controlled-beta", UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")),
    )
    events = [
        _verification_event(
            harbor_output,
            trial_name=trial_name,
            trial_id=trial_id,
        )
        for trial_name, trial_id in trial_inputs
    ]
    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks
    real_rename = shim.os.rename
    scripts: list[_RenameScript] = []
    artifact_paths: list[set[Path]] = []

    for event, verifier_dir, agent_bytes in events:
        script = _RenameScript(
            real_rename,
            verifier_dir=verifier_dir,
            harbor_output=harbor_output,
            state_path=state_path,
            rollback_fails=False,
        )
        monkeypatch.setattr(shim.os, "rename", script)
        await callback(event)
        scripts.append(script)
        artifact_paths.append(
            {
                script.paths[ROTATE_ORIGINAL][1],
                script.paths[INSTALL_REPLACEMENT][0],
            }
        )
        assert (verifier_dir / "reward-details.json").read_bytes() == agent_bytes

    await plugin.on_job_end(None)

    named_operations = (ROTATE_ORIGINAL, INSTALL_REPLACEMENT, ROLLBACK_ORIGINAL)
    assert [
        {
            operation: (
                script.operation_counts[operation],
                script.consumed_counts[operation],
                script.remaining(operation),
            )
            for operation in named_operations
        }
        for script in scripts
    ] == [
        {operation: (1, 1, 0) for operation in named_operations},
        {operation: (1, 1, 0) for operation in named_operations},
    ]
    assert artifact_paths[0].isdisjoint(artifact_paths[1])

    for (trial_name, trial_id), paths in zip(trial_inputs, artifact_paths, strict=True):
        canonical_id = str(trial_id)
        assert {path.name for path in paths} == {
            f"verifier-replacement-{canonical_id}",
            f"verifier-quarantine-{canonical_id}",
        }
        assert all(path.parent == state_path for path in paths)
        assert all(not path.is_relative_to(harbor_output) for path in paths)
        assert all(trial_name not in path.name for path in paths)

        status_path = state_path / f"isolation-status-{canonical_id}.json"
        assert json.loads(status_path.read_bytes()) == {
            "authority": "invalid",
            "reason": "verifier_isolation_unproven",
        }
        status_metadata = status_path.lstat()
        assert stat.S_ISREG(status_metadata.st_mode)
        assert status_metadata.st_uid == os.geteuid()
        assert status_metadata.st_nlink == 1
        assert stat.S_IMODE(status_metadata.st_mode) == 0o600
        assert trial_name.encode() not in status_path.read_bytes()
        assert str(harbor_output).encode() not in status_path.read_bytes()


@pytest.mark.parametrize(
    ("rollback_fails", "expected_reason", "expected_verifier_calls"),
    [
        pytest.param(False, "verifier_isolation_unproven", 1, id="rollback-restores"),
        pytest.param(True, "isolation_unavailable", 0, id="rollback-fails"),
    ],
)
async def test_r8_rotation_failure_uses_registered_harbor_verification_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rollback_fails: bool,
    expected_reason: str,
    expected_verifier_calls: int,
) -> None:
    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    event, verifier_dir, agent_bytes = _verification_event(harbor_output)
    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    exclusions_before = frozenset(job.config.retry.exclude_exceptions or ())

    await plugin.on_job_start(job)
    await plugin.on_job_start(job)
    callbacks = list(job.verification_callbacks)
    exclusions_after = frozenset(job.config.retry.exclude_exceptions or ())
    rename_script = _RenameScript(
        shim.os.rename,
        verifier_dir=verifier_dir,
        harbor_output=harbor_output,
        state_path=state_path,
        rollback_fails=rollback_fails,
    )
    monkeypatch.setattr(shim.os, "rename", rename_script)

    hook_error: BaseException | None = None
    verifier_callback_calls = 0
    second_agent_attempts = 0
    if callbacks:
        try:
            for callback in callbacks:
                await callback(event)
        except BaseException as exc:
            hook_error = exc
    if hook_error is None:
        verifier_callback_calls += 1
    elif job.would_retry(type(hook_error).__name__):
        second_agent_attempts += 1

    expected_exception = getattr(shim, ISOLATION_EXCEPTION, None)
    exception_is_exact = (
        expected_exception is not None and type(hook_error) is expected_exception
    )
    quarantine = rename_script.paths.get(ROTATE_ORIGINAL, (None, None))[1]
    replacement = rename_script.paths.get(INSTALL_REPLACEMENT, (None, None))[0]
    original_marker = verifier_dir / "agent-mounted-marker"
    restored_original = (
        original_marker.is_file()
        and (verifier_dir / "reward-details.json").read_bytes() == agent_bytes
    )
    quarantine_retained = bool(
        quarantine is not None
        and quarantine.is_dir()
        and (quarantine / "reward-details.json").read_bytes() == agent_bytes
    )
    allocated_quarantine_bytes = _allocated_bytes(quarantine)
    fixed_reason = _fixed_reason(state_path)
    await plugin.on_job_end(None)

    named_operations = (ROTATE_ORIGINAL, INSTALL_REPLACEMENT, ROLLBACK_ORIGINAL)
    observed = {
        "hook_registrations": len(callbacks),
        "retry_exclusion_delta": exclusions_after - exclusions_before,
        "existing_retry_exclusions_preserved": exclusions_before <= exclusions_after,
        "rename_counts": {
            operation: rename_script.operation_counts[operation]
            for operation in named_operations
        },
        "consumed_counts": {
            operation: rename_script.consumed_counts[operation]
            for operation in named_operations
        },
        "remaining_outcomes": {
            operation: rename_script.remaining(operation)
            for operation in named_operations
        },
        "path_contract_holds": rename_script.path_contract_holds,
        "event_specific_artifact_names": {
            rename_script.paths[ROTATE_ORIGINAL][1].name,
            rename_script.paths[INSTALL_REPLACEMENT][0].name,
        }
        == {
            f"verifier-quarantine-{event.trial_id}",
            f"verifier-replacement-{event.trial_id}",
        },
        "replacement_was_precreated": rename_script.replacement_was_precreated,
        "replacement_removed": replacement is not None and not replacement.exists(),
        "restored_original": restored_original,
        "quarantine_retained": quarantine_retained,
        "quarantine_removed": quarantine is not None and not quarantine.exists(),
        "quarantine_is_bounded": allocated_quarantine_bytes is not None
        and allocated_quarantine_bytes <= 16 * 1024 * 1024,
        "fixed_reason": fixed_reason,
        "status_is_private_and_value_free": _status_is_private_and_value_free(
            state_path, event.trial_id, expected_reason
        ),
        "verifier_callback_calls": verifier_callback_calls,
        "second_agent_attempts": second_agent_attempts,
        "hook_error_type": type(hook_error).__name__ if hook_error else None,
        "exception_is_exact": exception_is_exact,
    }
    expected = {
        "hook_registrations": 1,
        "retry_exclusion_delta": {ISOLATION_EXCEPTION},
        "existing_retry_exclusions_preserved": True,
        "rename_counts": {operation: 1 for operation in named_operations},
        "consumed_counts": {operation: 1 for operation in named_operations},
        "remaining_outcomes": {operation: 0 for operation in named_operations},
        "path_contract_holds": True,
        "event_specific_artifact_names": True,
        "replacement_was_precreated": True,
        "replacement_removed": True,
        "restored_original": not rollback_fails,
        "quarantine_retained": rollback_fails,
        "quarantine_removed": not rollback_fails,
        "quarantine_is_bounded": rollback_fails,
        "fixed_reason": expected_reason,
        "status_is_private_and_value_free": True,
        "verifier_callback_calls": expected_verifier_calls,
        "second_agent_attempts": 0,
        "hook_error_type": ISOLATION_EXCEPTION if rollback_fails else None,
        "exception_is_exact": rollback_fails,
    }
    assert observed == expected


_RESOURCE_REASON = "verifier_resource_bounds_exceeded"


def _make_resource_excess(verifier_dir: Path, variant: str) -> None:
    (verifier_dir / "reward-errors.json").write_text(
        '{"forged-secret":{"exception_type":"agent-forged-error"}}\n'
    )
    if variant == "entries":
        for index in range(1_024):
            (verifier_dir / f"attacker-entry-{index:04d}").touch()
    elif variant == "depth":
        current = verifier_dir
        for index in range(33):
            current = current / f"attacker-depth-{index:02d}"
            current.mkdir()
        (current / "payload").write_bytes(b"forged-deep-value\n")
    elif variant == "allocated-blocks":
        payload = verifier_dir / "attacker-allocated-payload"
        descriptor = os.open(payload, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            chunk = os.urandom(1024 * 1024)
            for _ in range(17):
                os.write(descriptor, chunk)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        assert payload.stat().st_blocks * 512 > 16 * 1024 * 1024
    else:  # pragma: no cover - test helper contract
        raise AssertionError(f"unknown resource variant: {variant}")


@pytest.mark.parametrize("variant", ["entries", "depth", "allocated-blocks"])
async def test_r12_resource_preflight_refuses_before_quarantine_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    variant: str,
) -> None:
    """An agent-controlled old tree cannot make an oversized retained quarantine."""

    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    event, verifier_dir, forged_details = _verification_event(harbor_output)
    _make_resource_excess(verifier_dir, variant)
    forged_errors = (verifier_dir / "reward-errors.json").read_bytes()
    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks

    real_rename = shim.os.rename
    rename_calls: list[tuple[Path, Path]] = []

    def traced_rename(source: Any, destination: Any) -> None:
        rename_calls.append((Path(source), Path(destination)))
        real_rename(source, destination)

    relative_stats = 0
    real_stat = shim.os.stat

    def traced_stat(path: Any, *args: Any, **kwargs: Any):
        nonlocal relative_stats
        if kwargs.get("dir_fd") is not None:
            relative_stats += 1
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(shim.os, "rename", traced_rename)
    monkeypatch.setattr(shim.os, "stat", traced_stat)
    await callback(event)
    await plugin.on_job_end(None)

    status_path = state_path / f"isolation-status-{event.trial_id}.json"
    status = json.loads(status_path.read_bytes()) if status_path.is_file() else None
    quarantine = state_path / f"verifier-quarantine-{event.trial_id}"
    replacement = state_path / f"verifier-replacement-{event.trial_id}"
    original_details = verifier_dir / "reward-details.json"
    original_errors = verifier_dir / "reward-errors.json"
    assert {
        "status": status,
        "rename_calls": rename_calls,
        "quarantine_created": quarantine.exists() or quarantine.is_symlink(),
        "replacement_retained": replacement.exists() or replacement.is_symlink(),
        "forged_details_stayed_original": original_details.is_file()
        and original_details.read_bytes() == forged_details,
        "forged_errors_stayed_original": original_errors.is_file()
        and original_errors.read_bytes() == forged_errors,
        "relative_stats_bounded": relative_stats <= 1_024,
        "forged_value_logged": (
            "agent-forged" in caplog.text or "forged-secret" in caplog.text
        ),
    } == {
        "status": {"authority": "invalid", "reason": _RESOURCE_REASON},
        "rename_calls": [],
        "quarantine_created": False,
        "replacement_retained": False,
        "forged_details_stayed_original": True,
        "forged_errors_stayed_original": True,
        "relative_stats_bounded": True,
        "forged_value_logged": False,
    }


@pytest.mark.parametrize("variant", ["entries", "allocated-blocks"])
async def test_r12_preflight_caps_are_job_wide(tmp_path: Path, variant: str) -> None:
    """Individually bounded trees cannot exceed the aggregate job allowance."""

    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    inputs = (
        ("first-trial", UUID("11111111-2222-4333-8444-555555555555")),
        ("second-trial", UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")),
    )
    events = [
        _verification_event(harbor_output, trial_name=name, trial_id=trial_id)
        for name, trial_id in inputs
    ]
    chunk = os.urandom(1024 * 1024)
    for _, verifier_dir, _ in events:
        if variant == "entries":
            for index in range(600):
                (verifier_dir / f"entry-{index:03d}").touch()
        else:
            payload = verifier_dir / "nine-mib-allocated"
            with payload.open("wb") as stream:
                for _ in range(9):
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            assert payload.stat().st_blocks * 512 >= 9 * 1024 * 1024

    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks
    for event, _, _ in events:
        await callback(event)
    await plugin.on_job_end(None)

    first_event, first_verifier, _ = events[0]
    second_event, second_verifier, _ = events[1]
    second_status = state_path / f"isolation-status-{second_event.trial_id}.json"
    assert {
        "first_rotated": not any(first_verifier.iterdir()),
        "first_quarantine": (
            state_path / f"verifier-quarantine-{first_event.trial_id}"
        ).is_dir(),
        "second_refused_before_rotation": any(second_verifier.iterdir()),
        "second_quarantine": (
            state_path / f"verifier-quarantine-{second_event.trial_id}"
        ).exists(),
        "second_status": json.loads(second_status.read_bytes()),
    } == {
        "first_rotated": True,
        "first_quarantine": True,
        "second_refused_before_rotation": True,
        "second_quarantine": False,
        "second_status": {"authority": "invalid", "reason": _RESOURCE_REASON},
    }
