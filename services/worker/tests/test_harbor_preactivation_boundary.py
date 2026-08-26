"""R24a: the complete preactivation runner/worker boundary.

This is the last rung before trust activation, so it is the rung that has to be
able to say what the boundary *is* rather than what it is not.  Three things are
proved here, all of them through callers that already exist:

1.  The untampered control is the baseline every tampered host state is measured
    against.  It runs the real worker terminal path over a platform-owned host
    state and is the only row here that reaches receipt publication.  When this
    rung was written it landed on ``invalid/verifier_isolation_unproven``, the
    single pre-activation placeholder; R4b has since converted exactly that
    classification into ``host_attested``, which is what this rung's
    carry-forward asked for and is the only assertion here that moved.

2.  The HMAC key that every END observation is signed with never exists outside
    its owner-only state file.  The key is the whole scheme: an attacker who can
    read it can forge any observation the platform would later attest.  So the
    key bytes are searched for across Harbor's argv, Harbor's environment,
    Harbor's log, Harbor's output tree, the persisted job directory, and the
    relational payload -- and the file itself is required to stay a 0600,
    single-link, owner-owned regular file *at classification time*, not only at
    plugin-attach time.

3.  Nothing in the production surface selects a fault path.  The fault seams the
    earlier rungs used are private test seams; production reads no environment
    variable, takes no flag, accepts no argument and honours no state file that
    could choose one.

The host-state matrix uses real filesystem state only -- real modes, real
hardlinks, real symlinks, real replacement.  Nothing here monkeypatches ``stat``
or fakes an inode, because the boundary is a filesystem boundary and a faked one
would prove nothing about it.  Two variants cannot be produced without
privileges this suite does not have; they skip with the exact reason rather than
being quietly dropped.

R6a's carry-forward is deliberately respected: this rung does not pre-empt R4b.
It never asserts that anything becomes trusted, and it never treats "the
topology gate did not divert" as evidence of anything.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import copy
import inspect
import json
import os
import re
import shutil
import stat
import sys
import textwrap
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_core.harbor_plugin_shim as shim
from ge_api.db.tables import Job, Trial, TrialCriterionResult, TrialReward
from ge_core import harbor_process, harbor_runtime
from ge_core.adapters import local_runner as local_runner_module
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor import provider_liveness
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.harbor.provider_liveness import DOCKER_CLIENT_ENV_NAMES
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"

#: The classification R4b converted into ``host_attested``. Every tampered host
#: state below still holds it, which is what makes the control's conversion a
#: conversion of one row rather than of the disposition it shared.
PLACEHOLDER = "verifier_isolation_unproven"

#: The reference stager's key. Thirty-two known bytes make "did these bytes
#: escape" a decidable question over every captured surface.
HMAC_KEY = bytes(range(32))


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _write_private(path: Path, payload: bytes) -> None:
    path.write_bytes(payload)
    os.chmod(path, 0o600)


@pytest.fixture(autouse=True)
def _absent_provider_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Staged trees have no live Docker session, so absence is deterministic."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - staged absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )


# --------------------------------------------------------------------------
# Host state, staged exactly where LocalHarborRunner puts it
# --------------------------------------------------------------------------


class StagedHostState:
    """The four real paths the runner owns, and the trial they describe."""

    def __init__(
        self,
        *,
        job_root: Path,
        output: Path,
        evidence_root: Path,
        state: Path,
        handoff: Path,
        trial_id: UUID,
        trial_name: str,
    ) -> None:
        self.job_root = job_root
        self.output = output
        self.evidence_root = evidence_root
        self.state = state
        self.handoff = handoff
        self.trial_id = trial_id
        self.trial_name = trial_name

    @property
    def receipt(self) -> Path:
        return self.state / "receipt.json"

    @property
    def hmac_key(self) -> Path:
        return self.state / "hmac.key"

    @property
    def verifier(self) -> Path:
        return self.output / self.trial_name / "verifier"


def _install_production_handoff(
    tmp_path: Path, platform_job_id: UUID
) -> StagedHostState:
    """Put the independent reference envelope behind the runner's real handoff.

    The envelope itself is staged by the frozen independent stager, then moved
    into the exact layout ``LocalHarborRunner`` creates:
    ``<work>/<job>/jobs/<job>`` for Harbor's output and
    ``<work>/<job>/evidence/.harbor-state-<nonce>`` behind
    ``<work>/<job>/.evidence-state.json``.  Everything the matrix below tampers
    with is therefore a path production really writes.
    """
    launch_nonce = uuid4()
    staging = tmp_path / "independent-reference-stage"
    staging_output = staging / "output"
    staging_output.mkdir(parents=True)
    output_identity = staging_output.stat()
    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=staging,
        binding=ReferenceRunBinding(
            platform_job_id=platform_job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
            launch_nonce=launch_nonce,
        ),
        hmac_key=HMAC_KEY,
    )

    job_root = tmp_path / "runner-work" / str(platform_job_id)
    output = job_root / "jobs" / str(platform_job_id)
    output.parent.mkdir(parents=True)
    os.replace(staged.output_dir, output)
    evidence_root = job_root / "evidence"
    evidence_root.mkdir(mode=0o700)
    os.chmod(evidence_root, 0o700)
    state = evidence_root / f".harbor-state-{launch_nonce.hex}"
    os.replace(staged.child_exit_path.parent, state)
    os.chmod(state, 0o700)
    state_identity = state.stat()
    handoff = job_root / harbor_evidence.LOCAL_HANDOFF_FILE
    _write_private(
        handoff,
        _json_bytes(
            {
                "format": harbor_evidence.LOCAL_HANDOFF_FORMAT,
                "platform_job_id": str(platform_job_id),
                "launch_nonce": str(launch_nonce),
                "state_name": state.name,
                "state_device": state_identity.st_dev,
                "state_inode": state_identity.st_ino,
            }
        ),
    )
    trial_result = json.loads(next(output.glob("*/result.json")).read_text())
    return StagedHostState(
        job_root=job_root,
        output=output,
        evidence_root=evidence_root,
        state=state,
        handoff=handoff,
        trial_id=UUID(trial_result["id"]),
        trial_name=trial_result["trial_name"],
    )


class _TerminalRunner:
    """Collect an already-paid terminal run; any launch is a test failure."""

    def __init__(self, output: Path) -> None:
        self.output = output
        self.result = json.loads((output / "result.json").read_text())
        self.submissions: list[JobSpec] = []
        self.cleanup_calls: list[UUID] = []

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        assert handle.output_dir == self.output
        return copy.deepcopy(self.result)

    def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        self.cleanup_calls.append(job_id)
        return EvidenceCleanupResult(complete=True, progressed=False)

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        raise AssertionError("the preactivation boundary must never relaunch Harbor")


async def _terminal_job(session, tmp_path: Path):
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    host = _install_production_handoff(tmp_path, job.job_id)
    runner = _TerminalRunner(host.output)
    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "already-paid-terminal-run"
    job.output_dir = str(host.output)
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.commit()
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(lease_seconds=60),
    )
    return job, host, runner, service


async def _persisted(session, job_id: UUID) -> dict[str, Any]:
    job = await session.get(Job, job_id)
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job_id))
    assert job is not None
    assert trial is not None
    criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    rewards = {
        (row.dimension, row.value)
        for row in await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    }
    return {
        "authority": {
            key: value
            for key, value in trial.harbor_payload.items()
            if key in (AUTHORITY_KEY, AUTHORITY_REASON_KEY)
        },
        "criteria": criteria,
        "rewards": rewards,
        "serialized": json.dumps(
            {"job": job.harbor_payload, "trial": trial.harbor_payload}, sort_keys=True
        ),
    }


# --------------------------------------------------------------------------
# 1. the untampered control
# --------------------------------------------------------------------------


async def test_r24a_untampered_control_is_the_activated_baseline(
    session, users, tmp_path: Path
) -> None:
    """The complete valid control is the run every tampered state is measured against.

    R4b flipped this from ``invalid/verifier_isolation_unproven`` to
    ``host_attested``: the carry-forward this rung recorded was that activation
    must convert exactly this classification and nothing adjacent to it. What
    R24a itself claims is unchanged and is what the rest of this assertion still
    pins -- the run is not relaunched, one trial is ingested, and the control is
    the row that reaches receipt publication over a private receipt.
    """
    job, host, runner, service = await _terminal_job(session, tmp_path)

    outcome = await service.poll(session, job)
    await session.commit()

    persisted = await _persisted(session, job.job_id)
    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert outcome.ingested.quarantined == ()
    assert runner.submissions == []
    assert persisted["authority"] == {AUTHORITY_KEY: "host_attested"}
    # The receipt is what makes the END-hashed sidecars believable, so criterion
    # metadata is persisted here and nowhere else in this file.
    assert persisted["criteria"] != []
    assert persisted["rewards"] == {("quality", 0.25), ("real_zero", 0.0)}
    # The control is the only case that reaches receipt publication. Every
    # refusal below is distinguishable from it by exactly this fact.
    assert host.receipt.is_file()
    receipt_metadata = host.receipt.lstat()
    assert stat.S_ISREG(receipt_metadata.st_mode)
    assert stat.S_IMODE(receipt_metadata.st_mode) == 0o600
    assert receipt_metadata.st_uid == os.geteuid()


async def test_r24a_persisted_evidence_never_contains_hmac_key_bytes(
    session, users, tmp_path: Path
) -> None:
    """No representation of the signing key survives into relational storage."""
    job, host, _runner, service = await _terminal_job(session, tmp_path)

    await service.poll(session, job)
    await session.commit()

    persisted = await _persisted(session, job.job_id)
    key = host.hmac_key.read_bytes()
    assert key == HMAC_KEY
    serialized = persisted["serialized"].encode()
    for representation in _key_representations(key):
        assert representation not in serialized


def _key_representations(key: bytes) -> tuple[bytes, ...]:
    """Every encoding a leak could plausibly take, not just the raw bytes."""
    return (
        key,
        key.hex().encode(),
        key.hex().upper().encode(),
        base64.b64encode(key),
        base64.b16encode(key),
        base64.b32encode(key),
        repr(key).encode(),
    )


# --------------------------------------------------------------------------
# 2. the host-state matrix -- real filesystem state only
# --------------------------------------------------------------------------

#: variant -> (exact invalid reason or ``None`` for the attested control, may a
#: receipt be sealed, did host-state discovery refuse the state directory
#: outright).
#:
#: The receipt column is the load-bearing one.  When this matrix was written no
#: row could be trusted, so authority alone could not separate a tampered host
#: state from the control and only the receipt column could.  R4b has since
#: activated the control, which sharpens rather than replaces that: the platform
#: must never be willing to seal a receipt over state whose privacy it did not
#: verify, and it must never attest one either.
#:
#: The discovery column names *where* each row was refused, which is what makes
#: a row discriminate its own mutation rather than merely landing on a shared
#: disposition.  ``True`` means ``_discover_local_state`` returned no state
#: directory at all, so nothing downstream ever ran.  ``False`` means discovery
#: accepted the state and a later contract refused it -- and for the three
#: deleted/emptied rows that distinction is the whole point, because it is what
#: separates "the privacy helper fired" from "the helper's deliberate
#: absent-file skip was taken and the run still failed closed".
HOST_STATE_VARIANTS: dict[str, tuple[str | None, bool, bool]] = {
    # The one row that is not a refusal, and the only one R4b converted.
    "untampered_control": (None, True, False),
    # -- the handoff itself
    "handoff_mode_widened": (PLACEHOLDER, False, True),
    "handoff_extra_hardlink": (PLACEHOLDER, False, True),
    # The handoff keeps its inode and its privacy, so discovery still resolves
    # a directory -- just the attacker's one, which carries no envelope.
    "handoff_same_inode_rewrite": (PLACEHOLDER, False, False),
    # -- the directories the handoff resolves through
    "evidence_dir_mode_widened": (PLACEHOLDER, False, True),
    "evidence_dir_symlink_swap": (PLACEHOLDER, False, True),
    "state_dir_mode_widened": (PLACEHOLDER, False, True),
    "state_dir_symlink_swap": (PLACEHOLDER, False, True),
    "state_dir_replaced_same_device": (PLACEHOLDER, False, True),
    "state_dir_replaced_cross_device": (PLACEHOLDER, False, True),
    "state_dir_owner_mismatch": (PLACEHOLDER, False, True),
    # -- the private files inside the state directory
    "hmac_key_mode_widened": (PLACEHOLDER, False, True),
    "hmac_key_extra_hardlink": (PLACEHOLDER, False, True),
    "hmac_key_symlink_swap": (PLACEHOLDER, False, True),
    "hmac_key_truncated_empty": (PLACEHOLDER, False, True),
    # Content, not privacy: the key stays a private single-link 0600 file, so
    # the helper passes it and the envelope digest is what refuses.
    "hmac_key_same_inode_rewrite": ("child_exit_unproven", False, False),
    "run_binding_mode_widened": (PLACEHOLDER, False, True),
    # The two deletions take the helper's absent-file skip. They must still
    # fail closed downstream, and they do so for two different reasons.
    "hmac_key_deleted": ("child_exit_unproven", False, False),
    "run_binding_deleted": (PLACEHOLDER, False, False),
    "end_observation_removed": ("observation_failed", False, False),
    # -- the END-observed artifacts themselves
    "artifact_same_inode_rewrite": ("artifact_hmac_mismatch", True, False),
    "artifact_replaced_new_inode": ("artifact_identity_mismatch", True, False),
    "artifact_extra_hardlink": ("artifact_identity_mismatch", True, False),
    "artifact_symlink_swap": ("artifact_identity_mismatch", True, False),
}


def _other_device_directory(reference: Path) -> Path | None:
    """A writable directory on a different filesystem, if this host has one."""
    device = reference.stat().st_dev
    candidates = [Path("/dev/shm"), Path("/run/shm")]
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidates.append(Path(runtime_dir))
    for candidate in candidates:
        try:
            if not candidate.is_dir() or candidate.stat().st_dev == device:
                continue
            if not os.access(candidate, os.W_OK | os.X_OK):
                continue
        except OSError:
            continue
        return candidate
    return None


def _apply_host_state_variant(
    variant: str, host: StagedHostState, tmp_path: Path
) -> None:
    """Produce one tampered host state using nothing but real filesystem calls."""
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)

    if variant == "untampered_control":
        return

    if variant == "handoff_mode_widened":
        os.chmod(host.handoff, 0o644)
        return
    if variant == "handoff_extra_hardlink":
        os.link(host.handoff, outside / "handoff-second-link")
        assert host.handoff.lstat().st_nlink == 2
        return
    if variant == "handoff_same_inode_rewrite":
        # The pathname keeps its inode; only the bytes change, and they now name
        # a state directory the attacker created rather than the launched one.
        impostor = host.evidence_root / (".harbor-state-" + "a" * 32)
        impostor.mkdir(mode=0o700)
        os.chmod(impostor, 0o700)
        before = host.handoff.lstat().st_ino
        payload = json.loads(host.handoff.read_bytes())
        identity = impostor.stat()
        payload["state_name"] = impostor.name
        payload["state_device"] = identity.st_dev
        payload["state_inode"] = identity.st_ino
        with host.handoff.open("r+b") as stream:
            stream.write(_json_bytes(payload))
            stream.truncate()
        assert host.handoff.lstat().st_ino == before
        return

    if variant == "evidence_dir_mode_widened":
        os.chmod(host.evidence_root, 0o755)
        return
    if variant == "evidence_dir_symlink_swap":
        relocated = host.job_root / "evidence-relocated"
        os.replace(host.evidence_root, relocated)
        host.evidence_root.symlink_to(relocated)
        assert host.evidence_root.is_symlink()
        return
    if variant == "state_dir_mode_widened":
        os.chmod(host.state, 0o750)
        return
    if variant == "state_dir_symlink_swap":
        relocated = host.evidence_root / "state-relocated"
        os.replace(host.state, relocated)
        host.state.symlink_to(relocated)
        assert host.state.is_symlink()
        return
    if variant == "state_dir_replaced_same_device":
        relocated = host.evidence_root / "state-original"
        os.replace(host.state, relocated)
        host.state.mkdir(mode=0o700)
        os.chmod(host.state, 0o700)
        for child in relocated.iterdir():
            shutil.copyfile(child, host.state / child.name)
            os.chmod(host.state / child.name, 0o600)
        assert host.state.stat().st_ino != relocated.stat().st_ino
        return
    if variant == "state_dir_replaced_cross_device":
        # A directory cannot be renamed across filesystems, and mounting one
        # over the launched pathname needs privileges this suite does not have.
        # State the reason rather than staging something that is not the case.
        other = _other_device_directory(host.state)
        pytest.skip(
            "cross-device replacement at a fixed pathname requires mount "
            "privileges: a directory cannot be renamed across filesystems, and "
            "binding one over the launched state pathname needs root. "
            + (
                f"A second writable filesystem is present at {other} but cannot "
                "be mounted there."
                if other
                else "This host also has no second writable filesystem."
            )
        )
    if variant == "state_dir_owner_mismatch":
        if os.geteuid() != 0:
            pytest.skip(
                "changing the owner of the launched state directory requires root"
            )
        os.chown(host.state, 65534, -1)  # pragma: no cover - root-only path
        return

    if variant == "hmac_key_mode_widened":
        os.chmod(host.hmac_key, 0o644)
        return
    if variant == "hmac_key_extra_hardlink":
        # The key bytes now exist at a pathname the state directory's 0700 mode
        # does not protect. Nothing about the key itself changed.
        leaked = outside / "leaked-hmac.key"
        os.link(host.hmac_key, leaked)
        os.chmod(outside, 0o755)
        assert host.hmac_key.lstat().st_nlink == 2
        assert leaked.read_bytes() == HMAC_KEY
        return
    if variant == "hmac_key_symlink_swap":
        leaked = outside / "world-readable-hmac.key"
        shutil.copyfile(host.hmac_key, leaked)
        os.chmod(leaked, 0o644)
        os.chmod(outside, 0o755)
        host.hmac_key.unlink()
        host.hmac_key.symlink_to(leaked)
        assert host.hmac_key.is_symlink()
        assert host.hmac_key.read_bytes() == HMAC_KEY
        return
    if variant == "hmac_key_same_inode_rewrite":
        before = host.hmac_key.lstat().st_ino
        with host.hmac_key.open("r+b") as stream:
            stream.write(bytes(range(32, 64)))
            stream.truncate()
        assert host.hmac_key.lstat().st_ino == before
        return
    if variant == "hmac_key_truncated_empty":
        # Emptying the key is a privacy failure, not a content one: a zero-byte
        # key is a key anyone can replace with their own.
        with host.hmac_key.open("r+b") as stream:
            stream.truncate(0)
        assert host.hmac_key.lstat().st_size == 0
        return
    if variant == "hmac_key_deleted":
        host.hmac_key.unlink()
        assert not host.hmac_key.exists() and not host.hmac_key.is_symlink()
        # The run binding is untouched, so the helper cannot be what refuses.
        binding_metadata = (host.state / "run-binding.json").lstat()
        assert stat.S_IMODE(binding_metadata.st_mode) == 0o600
        assert binding_metadata.st_nlink == 1
        return
    if variant == "run_binding_deleted":
        (host.state / "run-binding.json").unlink()
        assert not (host.state / "run-binding.json").exists()
        # The key is untouched, so the helper cannot be what refuses.
        key_metadata = host.hmac_key.lstat()
        assert stat.S_IMODE(key_metadata.st_mode) == 0o600
        assert key_metadata.st_nlink == 1 and key_metadata.st_size >= 32
        return
    if variant == "run_binding_mode_widened":
        os.chmod(host.state / "run-binding.json", 0o644)
        return
    if variant == "end_observation_removed":
        (host.state / "end-observation.json").unlink()
        return

    artifact = host.verifier / "reward-details.json"
    if variant == "artifact_same_inode_rewrite":
        before = artifact.lstat().st_ino
        payload = json.loads(artifact.read_bytes())
        payload["quality"][0]["score"] = 1.0
        with artifact.open("r+b") as stream:
            stream.write(_json_bytes(payload))
            stream.truncate()
        assert artifact.lstat().st_ino == before
        return
    if variant == "artifact_replaced_new_inode":
        before = artifact.lstat().st_ino
        staged_copy = host.verifier / ".reward-details.replacement"
        shutil.copyfile(artifact, staged_copy)
        os.replace(staged_copy, artifact)
        assert artifact.lstat().st_ino != before
        return
    if variant == "artifact_extra_hardlink":
        os.link(artifact, outside / "artifact-second-link")
        assert artifact.lstat().st_nlink == 2
        return
    assert variant == "artifact_symlink_swap"
    relocated = outside / "reward-details.json"
    shutil.copyfile(artifact, relocated)
    artifact.unlink()
    artifact.symlink_to(relocated)
    assert artifact.is_symlink()


@pytest.mark.parametrize("variant", sorted(HOST_STATE_VARIANTS))
async def test_r24a_tampered_host_state_has_an_exact_invalid_reason(
    session, users, tmp_path: Path, variant: str
) -> None:
    """Every real host-state mutation lands on its exact disposition."""
    expected_reason, receipt_allowed, discovery_refused = HOST_STATE_VARIANTS[variant]
    job, host, runner, service = await _terminal_job(session, tmp_path)
    _apply_host_state_variant(variant, host, tmp_path)

    outcome = await service.poll(session, job)
    await session.commit()

    persisted = await _persisted(session, job.job_id)
    # Where the refusal happened, read back from the same on-disk state the
    # caller classified. This is what makes each row discriminate its own
    # mutation instead of merely sharing a disposition with its neighbours.
    resolved_state, is_local = harbor_evidence._discover_local_state(  # noqa: SLF001
        host.output, job.job_id
    )
    attested = expected_reason is None
    observed = {
        "authority": persisted["authority"],
        "criteria_present": bool(persisted["criteria"]),
        "receipt_sealed": host.receipt.exists() or host.receipt.is_symlink(),
        "receipt_temp": (host.state / ".receipt.json.tmp").exists(),
        "relaunched": bool(runner.submissions),
        "host_attested": "host_attested" in persisted["serialized"],
        "claims_runner_owned_layout": is_local,
        "discovery_refused": resolved_state is None,
    }
    assert observed == {
        "authority": (
            {AUTHORITY_KEY: "host_attested"}
            if attested
            else {AUTHORITY_KEY: "invalid", AUTHORITY_REASON_KEY: expected_reason}
        ),
        # Sidecars are blocked for every refusal, so no criterion row may exist
        # regardless of which one fired. Only the attested control carries them.
        "criteria_present": attested,
        "receipt_sealed": receipt_allowed,
        "receipt_temp": False,
        "relaunched": False,
        "host_attested": attested,
        # Every row is the runner-owned layout, so a refusal is always a real
        # refusal and never a silent fall-through to the compatibility path.
        "claims_runner_owned_layout": True,
        "discovery_refused": discovery_refused,
    }
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert outcome.ingested.quarantined == ()


# --------------------------------------------------------------------------
# 3. the launched Harbor boundary
# --------------------------------------------------------------------------


def _write_capturing_harbor(
    path: Path, *, capture_dir: Path, capture_source: Path
) -> Path:
    """A configured Harbor that records its own argv/environment, then exits.

    It copies the immutable capture into the output directory Harbor would have
    written, so the launched run leaves a real output tree to scan.  It records
    nothing else and selects nothing: the executable is a witness, not a seam.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    capture_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            f"""\
            import json
            import os
            import pathlib
            import shutil
            import sys

            import yaml

            CAPTURE_DIR = pathlib.Path({str(capture_dir)!r})
            SOURCE = pathlib.Path({str(capture_source)!r})

            args = sys.argv[1:]
            config = yaml.safe_load(
                pathlib.Path(args[args.index("-c") + 1]).read_text()
            )
            job_name = str(config["job_name"])
            output = pathlib.Path(config["jobs_dir"]) / job_name
            shutil.copytree(SOURCE, output)
            (CAPTURE_DIR / (job_name + ".json")).write_text(
                json.dumps(
                    {{
                        "argv": sys.argv,
                        "env": dict(os.environ),
                        "cwd": os.getcwd(),
                    }},
                    sort_keys=True,
                )
            )
            """
        )
    )
    path.chmod(0o755)
    return path


async def _await_terminal(
    runner: LocalHarborRunner, handle: RunHandle, *, timeout: float = 30.0
) -> RunHandle:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        handle = await runner.status(handle)
        if handle.status in (RunStatus.SUCCEEDED, RunStatus.FAILED):
            return handle
        await asyncio.sleep(0.05)
    raise AssertionError(f"job never finished; last status {handle.status}")


def _exposed_surface(job_dir: Path, state: Path, capture: dict[str, Any]) -> bytes:
    """Everything a local reader can see that is not the private state file."""
    parts = [
        json.dumps(
            {"argv": capture["argv"], "env": capture["env"], "cwd": capture["cwd"]},
            sort_keys=True,
        ).encode()
    ]
    for entry in sorted(job_dir.rglob("*")):
        if entry.is_relative_to(state):
            continue
        metadata = entry.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            continue
        parts.append(entry.read_bytes())
    return b"\n".join(parts)


async def test_r24a_hmac_key_never_leaves_its_owner_only_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launch Harbor for real, then look for the key everywhere it is not."""
    monkeypatch.setenv("GE_R24A_HOST_SECRET", "must-not-reach-harbor")
    runtime = tmp_path / uuid4().hex
    captures = runtime / "captures"
    harbor = _write_capturing_harbor(
        runtime / "bin" / "harbor", capture_dir=captures, capture_source=FIXTURE
    )
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "nop"}], "n_attempts": 1},
        environment="docker",
    )

    handle = await _await_terminal(runner, await runner.submit(spec))

    assert handle.status is RunStatus.SUCCEEDED
    capture = json.loads((captures / f"{spec.job_id}.json").read_text())
    job_dir = runner.job_dir(spec.job_id)
    handoff = json.loads((job_dir / harbor_evidence.LOCAL_HANDOFF_FILE).read_bytes())
    state = job_dir / "evidence" / handoff["state_name"]
    key_path = state / "hmac.key"
    key = key_path.read_bytes()
    assert len(key) >= 32

    # The private channel is a *pathname* on argv, never the bytes it names.
    plugin_kwargs = [
        capture["argv"][index + 1]
        for index, value in enumerate(capture["argv"])
        if value == "--plugin-kwarg"
    ]
    assert len(plugin_kwargs) == 1
    kwarg_name, kwarg_value = plugin_kwargs[0].split("=", 1)
    assert kwarg_name == "state_path"
    assert Path(kwarg_value).resolve() == state.resolve()

    exposed = _exposed_surface(job_dir, state, capture)
    for representation in _key_representations(key):
        assert representation not in exposed

    # The file that does hold the key stays owner-only, single-link and regular.
    metadata = key_path.lstat()
    assert stat.S_ISREG(metadata.st_mode)
    assert metadata.st_uid == os.geteuid()
    assert metadata.st_nlink == 1
    assert stat.S_IMODE(metadata.st_mode) == 0o600
    state_metadata = state.lstat()
    assert stat.S_ISDIR(state_metadata.st_mode)
    assert state_metadata.st_uid == os.geteuid()
    assert stat.S_IMODE(state_metadata.st_mode) == 0o700
    assert not state.is_relative_to(handle.output_dir)

    # Layer 1 of the child environment is a fixed allowlist, so an unrelated
    # host variable cannot ride along beside the state pathname.
    assert "GE_R24A_HOST_SECRET" not in capture["env"]
    assert set(capture["env"]) <= {
        "PATH",
        "PYTHONPATH",
        "LC_CTYPE",
        "__CF_USER_TEXT_ENCODING",
        *DOCKER_CLIENT_ENV_NAMES,
    }


async def test_r24a_launched_boundary_advertises_no_fault_selector(
    tmp_path: Path,
) -> None:
    """Nothing Harbor can see names a fault path it could be asked to take."""
    runtime = tmp_path / uuid4().hex
    captures = runtime / "captures"
    harbor = _write_capturing_harbor(
        runtime / "bin" / "harbor", capture_dir=captures, capture_source=FIXTURE
    )
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "nop"}], "n_attempts": 1},
        environment="docker",
    )

    handle = await _await_terminal(runner, await runner.submit(spec))

    assert handle.status is RunStatus.SUCCEEDED
    capture = json.loads((captures / f"{spec.job_id}.json").read_text())
    job_dir = runner.job_dir(spec.job_id)
    handoff = json.loads((job_dir / harbor_evidence.LOCAL_HANDOFF_FILE).read_bytes())
    state = job_dir / "evidence" / handoff["state_name"]

    surface = json.dumps(
        {"argv": capture["argv"], "env": capture["env"], "cwd": capture["cwd"]},
        sort_keys=True,
    )
    surface += "\n" + "\n".join(sorted(path.name for path in state.iterdir()))
    surface += "\n" + (job_dir / "job.yaml").read_text()
    # `--plugin` and `--plugin-kwarg` are the whole plugin channel and are
    # asserted exactly above; neither carries any selector vocabulary.
    assert _fault_vocabulary(surface) == []


# --------------------------------------------------------------------------
# 4. the production surface itself
# --------------------------------------------------------------------------

#: The vocabulary a fault-selection channel would have to speak.  Matched on
#: word boundaries, because the point is to catch a *selector* -- `fault`,
#: `_FaultOps`, an errno a fixture wants raised -- and not ordinary words that
#: happen to contain them (`default`, `setdefault`, `_inject_channels`).
_FAULT_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:faultops|fault|enospc|erofs|read[-_]?only|fail[-_]?point)",
    re.IGNORECASE,
)


def _fault_vocabulary(text: str) -> list[str]:
    return sorted({match.group(0) for match in _FAULT_PATTERN.finditer(text)})


#: The probe list this guard is calibrated against. A selector name is a hit
#: however it is suffixed or separated; an ordinary word that merely ends in the
#: same letters is not. The leading lookbehind is what does the work -- `default`
#: fails it because `f` follows `e`, while `_FaultOps` and `GE_HARBOR_FAULT_POINT`
#: pass it because `_` is not alphanumeric. There is deliberately no trailing
#: boundary: a name that *starts* with a selector word is a selector name, so
#: `faults`, `faulty` and `fault2` must all be caught.
FAULT_PATTERN_PROBES: dict[str, bool] = {
    # must stay clean -- ordinary vocabulary the production surface really uses
    "default": False,
    "setdefault": False,
    "defaults": False,
    "/tmp/ge-default": False,
    "some-default-path": False,
    "config.setdefault('env', {})": False,
    "vault": False,
    "_inject_channels": False,
    # must be caught -- anything that could name a fault path
    "fault": True,
    "faults": True,
    "faulty": True,
    "fault2": True,
    "_FaultOps": True,
    "fault_ops": True,
    "--fault-point": True,
    "GE_HARBOR_FAULT_POINT": True,
    "fail_point": True,
    "fail-points": True,
    "ENOSPC": True,
    "EROFS": True,
    "read_only": True,
    "readonly": True,
    "read-only-root": True,
}


@pytest.mark.parametrize("probe", sorted(FAULT_PATTERN_PROBES))
def test_r24a_fault_pattern_catches_selectors_without_catching_defaults(
    probe: str,
) -> None:
    """Pin the guard's own calibration, so sharpening it cannot silently blunt it.

    The first version of this pattern used ``\\b``, which does not fire inside
    ``GE_HARBOR_FAULT_POINT`` because ``_`` is a word character -- a mutation
    walked straight past the guard. This table is the regression for that class
    of miss in both directions.
    """
    assert bool(_fault_vocabulary(probe)) is FAULT_PATTERN_PROBES[probe]


#: Every production module the preactivation boundary is built from.
_PRODUCTION_MODULES = (
    harbor_evidence,
    shim,
    harbor_process,
    harbor_runtime,
    local_runner_module,
    provider_liveness,
)

#: The only environment names production reads: the Docker client context
#: Harbor and the liveness probe must share, plus PATH. Anything else appearing
#: here would be a channel a caller could use to steer the boundary.
_ALLOWED_ENVIRONMENT_NAMES = frozenset({"PATH", *DOCKER_CLIENT_ENV_NAMES})


def _touches_process_environment(source: str) -> bool:
    """Whether a module reads the ambient process environment at all."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in ("environ", "environb", "getenv", "getenvb")
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ):
            return True
    return False


def test_r24a_only_the_docker_context_helpers_read_the_process_environment() -> None:
    """An environment variable is the cheapest fault selector; there is none.

    Two production modules touch the ambient environment, and both do it for the
    same reason: Harbor and the liveness probe must select the same Docker
    client context or "the agent's session is gone" means nothing.  Every other
    module in the boundary reads none, so there is no name a caller could set to
    steer classification, rotation, receipt publication, or the launch.
    """
    observed = {
        module.__name__: _touches_process_environment(
            Path(inspect.getsourcefile(module) or "").read_text()
        )
        for module in _PRODUCTION_MODULES
    }
    assert observed == {
        "ge_core.harbor.evidence": False,
        "ge_core.harbor_plugin_shim": True,
        "ge_core.harbor_process": False,
        "ge_core.harbor_runtime": False,
        "ge_core.adapters.local_runner": False,
        "ge_core.harbor.provider_liveness": True,
    }


def test_r24a_docker_context_helpers_pass_through_a_fixed_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hostile environment cannot reach Harbor through either helper."""
    hostile = {
        "GE_HARBOR_FAULT": "observation_failed",
        "GE_EVIDENCE_FAULT_OPS": "1",
        "GE_HARBOR_FAULT_POINT": "second_rename",
        "HARBOR_PLUGIN_STATE": "/tmp/attacker-state",
        "AWS_SECRET_ACCESS_KEY": "must-not-propagate",
    }
    for name, value in hostile.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    provider_liveness._reset_docker_client_environment_for_testing()  # noqa: SLF001

    observed = {
        "shim": set(shim._docker_client_environment()),  # noqa: SLF001
        "liveness": set(provider_liveness.docker_client_environment()),
    }

    provider_liveness._reset_docker_client_environment_for_testing()  # noqa: SLF001
    assert shim._DOCKER_CLIENT_ENV_NAMES == DOCKER_CLIENT_ENV_NAMES  # noqa: SLF001
    for label, names in observed.items():
        assert names <= _ALLOWED_ENVIRONMENT_NAMES, label
        assert "DOCKER_HOST" in names, label


def test_r24a_no_production_entry_point_accepts_an_operations_selector() -> None:
    """The public callers expose no parameter that could choose a fault path."""
    observed = {}
    for function in (
        harbor_evidence.inspect_completed_run,
        harbor_evidence.inspect_completed_runs,
        harbor_evidence.reconcile_completed_runs,
        harbor_evidence.gc_plugin_state_pass,
        LocalHarborRunner.__init__,
        LocalHarborRunner.submit,
        LocalHarborRunner.discard_secrets,
        shim.PlatformEvidencePlugin.__init__,
    ):
        parameters = sorted(inspect.signature(function).parameters)
        observed[f"{function.__module__}.{function.__qualname__}"] = parameters
    for qualified_name, parameters in observed.items():
        for parameter in parameters:
            assert not any(
                label in parameter.lower() for label in ("ops", "fault", "inject")
            ), f"{qualified_name} exposes {parameter}"


def test_r24a_supervisor_argv_surface_is_frozen_and_selector_free() -> None:
    """The supervisor's flags are the complete argv channel; none selects a fault."""
    parser_source = Path(inspect.getsourcefile(harbor_process) or "").read_text()
    tree = ast.parse(parser_source)
    options = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }
    assert options == {
        "--harbor-bin",
        "--config",
        "--agent-channel",
        "--verifier-channel",
        "--runtime-config",
        "--ephemeral",
        "--runtime-state",
        "--runtime-id",
        "--job-id",
        "--recovery-handle",
        "--output-dir",
        "--log",
        "--exit-code",
        "--plugin",
        "--plugin-state",
    }


def test_r24a_only_the_real_operations_reach_the_production_core() -> None:
    """Every production construction of the core passes ``_RealOps()``."""
    source = Path(inspect.getsourcefile(harbor_evidence) or "").read_text()
    tree = ast.parse(source)
    constructions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_ObservationRotationCore"
    ]
    assert constructions
    observed = []
    for node in constructions:
        assert len(node.args) == 1 and not node.keywords
        argument = node.args[0]
        assert isinstance(argument, ast.Call) and isinstance(argument.func, ast.Name)
        observed.append(argument.func.id)
    assert set(observed) == {"_RealOps"}
    # The shim's rotation core is likewise fixed to its private real operations.
    shim_source = Path(inspect.getsourcefile(shim) or "").read_text()
    shim_tree = ast.parse(shim_source)
    assignments = [
        node
        for node in ast.walk(shim_tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute) and target.attr == "_ops"
            for target in node.targets
        )
    ]
    assert assignments
    for node in assignments:
        assert isinstance(node.value, ast.Call)
        assert isinstance(node.value.func, ast.Name)
        assert node.value.func.id == "_FilesystemOps"


def test_r24a_production_modules_name_no_fault_vocabulary() -> None:
    """No production identifier, string, or flag reads as a fault selector."""
    observed = {}
    for module in _PRODUCTION_MODULES:
        source = Path(inspect.getsourcefile(module) or "").read_text()
        tree = ast.parse(source)
        hits: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                candidate = node.id
            elif isinstance(node, ast.Attribute):
                candidate = node.attr
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                candidate = node.name
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                candidate = node.value
            else:
                continue
            hits.update(_fault_vocabulary(candidate))
        observed[module.__name__] = sorted(hits)
    assert observed == {module.__name__: [] for module in _PRODUCTION_MODULES}
