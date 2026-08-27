"""R4b: the first trust-producing head.

Every rung before this one proved a way for the platform to *refuse*. This is
the rung that has to prove it can accept -- once, exactly, and only when every
predicate the earlier rungs established holds at the same moment.

Three things are proved here, all through callers that already exist:

1.  The untampered real single-step separate control, run through the worker's
    terminal ingest path over a runner-owned host state, produces exactly one
    host-attested receipt: authority ``host_attested`` with no reason, one
    sealed private ``receipt.json`` whose bytes are the canonical proof, and --
    because the receipt is what makes the sidecars believable -- the criterion
    rows END hashed, persisted for the first time.

2.  The same control reference-staged and read through the non-publishing
    caller is host-attested too. Trust is a property of the validated state,
    not of who happened to ask.

3.  Activation is a conjunction, not a fall-through. Each predicate is negated
    one at a time -- the Harbor job identity is left unasserted, each private
    state file loses its owner-only mode, the state directory loses its, the
    verifier scope's rotation stops being recorded or stops describing the
    directory END hashed, and each of the three topology axes stops being
    *declared* rather than being declared wrong -- and every single negation
    puts the run back on ``invalid/verifier_isolation_unproven``.

4.  Trust has one decision point, and only classifier-produced evidence can
    reach it: the manual ingest path R18 has not written yet cannot request it,
    and an attested projection carrying a reason is quarantined rather than
    persisted.

5.  The two job-scope terms no per-trial mutation can move are pinned
    separately -- a sibling scope whose identity stops cohering takes the job's
    attestation with it, and a publication that yields no digest cannot attest.

Point 3 is R24a's carry-forward, and it is the whole reason this file is more
than one assertion. An implementation that attested whenever the R5a/R6a
topology divert did not fire would satisfy points 1 and 2 and still be wrong:
the cases below declare *nothing*, which is not the same as declaring the
supported topology, and R6a's own fail-closed matrix already recorded that the
two stop being interchangeable exactly here.

This rung does not rerun the R10a/R14a/R15a/R16a/R17a/R24a tamper matrices
through the now trust-producing caller. That is G5/G6/G10/G14/G15/G16/G17/G24,
a distinct test-only head that follows this one; those suites are run unchanged
at this head instead.
"""

from __future__ import annotations

import ast
import errno
import inspect as inspect_module
import json
import os
import shutil
import stat
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from test_harbor_preactivation_boundary import (
    FIXTURE,
    HMAC_KEY,
    _persisted,
    _terminal_job,
)
from test_harbor_rotation_faults import (
    _HookJob,
    _private_plugin_state,
    _verification_event,
)

import ge_core.harbor_plugin_shim as shim
from ge_api.services.results import _evidence_projection, _TrialEvidence
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.evidence import FilesystemEvidence, inspect_completed_run
from ge_core.ports.runner import RunStatus

AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"

#: The classification every earlier rung's valid control was pinned to, and the
#: one this rung converts. Every negation below must land back on it.
PLACEHOLDER = "verifier_isolation_unproven"
ATTESTED = "host_attested"


@pytest.fixture(autouse=True)
def _absent_provider_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Staged trees cannot consult host Docker state for absence proof."""
    for operations in (
        harbor_evidence._RealOps,  # noqa: SLF001 - staged absence proof
        shim._FilesystemOps,  # noqa: SLF001 - staged absence proof
    ):
        monkeypatch.setattr(
            operations,
            "provider_session_state",
            lambda _self, _session_id: "absent",
        )


def _trial_dir(capture: Path) -> Path:
    return next(path.parent for path in capture.glob("*/result.json"))


# --------------------------------------------------------------------------
# 1. the untampered control through the worker's terminal ingest path
# --------------------------------------------------------------------------


async def test_r4b_untampered_control_produces_one_host_attested_receipt(
    session, users, tmp_path: Path
) -> None:
    """The complete valid control becomes trusted evidence, exactly once."""
    job, host, runner, service = await _terminal_job(session, tmp_path)

    outcome = await service.poll(session, job)
    await session.commit()

    persisted = await _persisted(session, job.job_id)
    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert outcome.ingested.quarantined == ()
    assert runner.submissions == []
    # Authority is attested and carries no reason: a reason is what a refusal
    # has to explain, and there is no refusal here.
    assert persisted["authority"] == {AUTHORITY_KEY: ATTESTED}
    assert persisted["rewards"] == {("quality", 0.25), ("real_zero", 0.0)}
    # The receipt is what makes END's hashes believable, so the criterion rows
    # it covers are persisted for the first time on this rung.
    assert {(row.dimension, row.criterion_id) for row in persisted["criteria"]} == {
        ("quality", "quality-recovered"),
        ("quality", "quality-evidence"),
        ("quality", "quality-empty-agent"),
        ("real_zero", "real-zero"),
    }

    # Exactly one receipt, private, and holding the canonical proof.
    receipts = sorted(
        entry.name for entry in host.state.iterdir() if entry.name.startswith("receipt")
    )
    assert receipts == ["receipt.json"]
    assert not (host.state / ".receipt.json.tmp").exists()
    metadata = host.receipt.lstat()
    assert stat.S_ISREG(metadata.st_mode)
    assert stat.S_IMODE(metadata.st_mode) == 0o600
    assert metadata.st_nlink == 1
    assert metadata.st_uid == os.geteuid()
    receipt = json.loads(host.receipt.read_bytes())
    assert receipt["format"] == "ge-platform-receipt-v1"
    assert receipt["platform_job_id"] == str(job.job_id)

    # Activation may not become a way for key bytes to escape.
    assert HMAC_KEY not in persisted["serialized"].encode()
    assert HMAC_KEY.hex().encode() not in persisted["serialized"].encode()


# --------------------------------------------------------------------------
# 2 and 3. the reference-staged control and the necessity of each predicate
# --------------------------------------------------------------------------

#: Each entry negates exactly one activation predicate of the reference-staged
#: supported control. ``None`` is the control itself.
#:
#: Every negation here removes a *positive declaration* rather than making a
#: declaration wrong. That is the distinction R24a carried forward: an
#: implementation that attested whenever nothing refused would pass the control
#: and fail every row below it.
NEGATIONS = (
    "harbor_job_identity_not_asserted",
    "rotation_not_recorded",
    "rotation_receipt_mode_widened",
    "rotation_receipt_names_another_scope",
    "hmac_key_mode_widened",
    "run_binding_mode_widened",
    "state_dir_mode_widened",
    "single_step_not_declared",
    "verifier_mode_not_declared",
    "environment_not_declared",
)


def _stage_control(
    destination: Path,
    capture: Path,
    platform_job_id: UUID,
    *,
    rotated_verifier: bool = True,
):
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    harbor_result = json.loads((capture / "result.json").read_text())
    return stage_reference_run(
        capture=capture,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=platform_job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=HMAC_KEY,
        rotated_verifier=rotated_verifier,
    )


def _apply_pre_stage_negation(capture: Path, negation: str | None) -> None:
    """Remove one topology declaration before the stager pins the bytes."""
    trial = _trial_dir(capture)
    if negation in ("single_step_not_declared", "verifier_mode_not_declared"):
        result = json.loads((trial / "result.json").read_text())
        result.pop(
            "step_results"
            if negation == "single_step_not_declared"
            else "verifier_environment_mode"
        )
        (trial / "result.json").write_text(json.dumps(result) + "\n")
    elif negation == "environment_not_declared":
        lock = json.loads((trial / "lock.json").read_text())
        lock.pop("environment")
        (trial / "lock.json").write_text(json.dumps(lock) + "\n")


def _rotation_receipt(state: Path) -> Path:
    [path] = state.glob("rotation-status-*.json")
    return path


def _apply_post_stage_negation(state: Path, negation: str | None) -> None:
    """Take one private-state guarantee away after staging wrote it."""
    if negation == "hmac_key_mode_widened":
        os.chmod(state / "hmac.key", 0o644)
    elif negation == "run_binding_mode_widened":
        os.chmod(state / "run-binding.json", 0o644)
    elif negation == "state_dir_mode_widened":
        os.chmod(state, 0o755)
    elif negation == "rotation_receipt_mode_widened":
        os.chmod(_rotation_receipt(state), 0o644)
    elif negation == "rotation_receipt_names_another_scope":
        # Same-inode rewrite: the receipt stays a private file of this run and
        # keeps its own identity, but stops describing the directory END hashed.
        # This is what a receipt lifted from another rotation would look like.
        receipt = _rotation_receipt(state)
        before = receipt.lstat().st_ino
        document = json.loads(receipt.read_bytes())
        document["verifier_inode"] = document["verifier_inode"] + 1
        with receipt.open("r+b") as stream:
            stream.write((json.dumps(document, sort_keys=True) + "\n").encode())
            stream.truncate()
        assert receipt.lstat().st_ino == before


def _classify(tmp_path: Path, negation: str | None) -> FilesystemEvidence:
    label = negation or "control"
    capture = tmp_path / f"{label}-capture"
    shutil.copytree(FIXTURE, capture)
    _apply_pre_stage_negation(capture, negation)

    platform_job_id = uuid4()
    destination = tmp_path / f"{label}-stage"
    staged = _stage_control(
        destination,
        capture,
        platform_job_id,
        rotated_verifier=negation != "rotation_not_recorded",
    )
    _apply_post_stage_negation(destination / "platform-state", negation)

    harbor_job_id = UUID(json.loads((capture / "result.json").read_text())["id"])
    trial_id = UUID(json.loads((_trial_dir(capture) / "result.json").read_text())["id"])
    return inspect_completed_run(
        staged.output_dir,
        expected_platform_job_id=platform_job_id,
        expected_harbor_job_id=(
            None if negation == "harbor_job_identity_not_asserted" else harbor_job_id
        ),
        trial_id=trial_id,
    )


def test_r4b_reference_staged_control_is_host_attested(tmp_path: Path) -> None:
    """The non-publishing caller reaches the same trust over the same state."""
    assert _classify(tmp_path, None) == FilesystemEvidence(ATTESTED, None, True)


@pytest.mark.parametrize("negation", NEGATIONS)
def test_r4b_every_activation_predicate_is_necessary(
    tmp_path: Path, negation: str
) -> None:
    """Removing any one positive declaration returns the run to the placeholder."""
    assert _classify(tmp_path, negation) == FilesystemEvidence(
        "invalid", PLACEHOLDER, False
    )


# --------------------------------------------------------------------------
# 4. one place decides
# --------------------------------------------------------------------------


def _attesting_constructions(tree: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "FilesystemEvidence"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == ATTESTED
    ]


def test_r4b_exactly_one_production_site_emits_host_attested() -> None:
    """Trust has a single decision point, inside the batch classifier."""
    source = Path(inspect_module.getsourcefile(harbor_evidence) or "").read_text()
    tree = ast.parse(source)
    assert len(_attesting_constructions(tree)) == 1

    enclosing = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _attesting_constructions(node)
    ]
    assert enclosing == ["inspect_batch"]


def test_r4b_the_evidence_projection_is_closed() -> None:
    """The projection admits exactly two shapes, and invents neither.

    Renamed from ``..._manual_ingest_cannot_request_host_attested``, which
    claimed more than it proves: the projection *accepts* attested evidence by
    design -- that is how classifier output reaches the database -- so no
    behavioural test here can show that a second caller is impossible. That
    property is "no second construction site exists", which only a structural
    guard can express, and
    ``services/api/tests/test_r4b_trust_ingest_boundary.py`` is where it now
    lives.

    What is checkable here is that the projection is closed at both ends. An
    ingest supplying no classifier evidence at all -- the manual ``RunBinding``
    path R18 has not written yet -- projects the compatibility authority. An
    attested projection carrying a reason is a contradiction and quarantines
    rather than persisting a trusted authority nobody can account for.
    """
    assert _evidence_projection(_TrialEvidence()) == {
        AUTHORITY_KEY: "legacy_unverified"
    }
    assert _evidence_projection(_TrialEvidence(authority=ATTESTED)) == {
        AUTHORITY_KEY: ATTESTED
    }
    with pytest.raises(ValueError):
        _evidence_projection(
            _TrialEvidence(authority=ATTESTED, reason="verifier_isolation_unproven")
        )


# --------------------------------------------------------------------------
# 5. the two job-scope terms that only a sibling or a seam can move
# --------------------------------------------------------------------------


def _two_trial_capture(destination: Path) -> tuple[Path, str, UUID, str, UUID]:
    """The control plus one structurally identical sibling with its own identity."""
    shutil.copytree(FIXTURE, destination)
    first = _trial_dir(destination)
    first_result = json.loads((first / "result.json").read_text())

    second_name = f"{first.name}-sibling"
    second = destination / second_name
    shutil.copytree(first, second)
    second_result = json.loads((second / "result.json").read_text())
    second_result["id"] = str(uuid4())
    second_result["trial_name"] = second_name
    (second / "result.json").write_text(json.dumps(second_result) + "\n")

    return (
        destination,
        first.name,
        UUID(first_result["id"]),
        second_name,
        UUID(second_result["id"]),
    )


def test_r4b_a_sibling_identity_refusal_withholds_trust_from_the_whole_job(
    tmp_path: Path,
) -> None:
    """One incoherent scope takes the job's attestation with it.

    R15a established that job-level identity incoherence withholds the receipt.
    A withheld receipt cannot attest the scopes that happen to be coherent
    either, so the surviving trial returns to the placeholder rather than being
    trusted on the strength of its own bytes.
    """
    capture, _first_name, first_id, second_name, second_id = _two_trial_capture(
        tmp_path / "two-trial-capture"
    )
    platform_job_id = uuid4()
    staged = _stage_control(tmp_path / "two-trial-stage", capture, platform_job_id)
    harbor_job_id = UUID(json.loads((capture / "result.json").read_text())["id"])

    coherent = harbor_evidence.inspect_completed_runs(
        staged.output_dir,
        expected_platform_job_id=platform_job_id,
        expected_harbor_job_id=harbor_job_id,
        trial_ids=(first_id, second_id),
    )
    assert coherent == {
        first_id: FilesystemEvidence(ATTESTED, None, True),
        second_id: FilesystemEvidence(ATTESTED, None, True),
    }

    # Same-inode rewrite of the sibling's pinned result, after END hashed it.
    sibling_result = staged.output_dir / second_name / "result.json"
    before = sibling_result.lstat().st_ino
    document = json.loads(sibling_result.read_text())
    document["task_name"] = "rewritten-after-end"
    sibling_result.write_text(json.dumps(document) + "\n")
    assert sibling_result.lstat().st_ino == before

    incoherent = harbor_evidence.inspect_completed_runs(
        staged.output_dir,
        expected_platform_job_id=platform_job_id,
        expected_harbor_job_id=harbor_job_id,
        trial_ids=(first_id, second_id),
    )
    assert incoherent == {
        first_id: FilesystemEvidence("invalid", PLACEHOLDER, False),
        second_id: FilesystemEvidence("invalid", "result_identity_mismatch", False),
    }


def test_r4b_publication_that_yields_no_digest_cannot_attest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt the platform cannot name is not a receipt it may attest.

    ``_publish_receipt`` reports either a digest or a reason today, so this is a
    defensive term rather than a reachable state. It is pinned anyway: an
    unpinned conjunct in a trust gate is one a later refactor can delete without
    anything noticing, and this one is what ties the attestation to a receipt
    that actually exists.
    """
    capture = tmp_path / "no-digest-capture"
    shutil.copytree(FIXTURE, capture)
    platform_job_id = uuid4()
    staged = _stage_control(tmp_path / "no-digest-stage", capture, platform_job_id)
    harbor_job_id = UUID(json.loads((capture / "result.json").read_text())["id"])
    trial_id = UUID(json.loads((_trial_dir(capture) / "result.json").read_text())["id"])

    monkeypatch.setattr(
        harbor_evidence._ObservationRotationCore,  # noqa: SLF001 - publish seam
        "_publish_receipt",
        lambda _self, _state, _payload: (None, None),
    )
    classified = harbor_evidence.reconcile_completed_runs(
        staged.output_dir,
        expected_platform_job_id=platform_job_id,
        expected_harbor_job_id=harbor_job_id,
        trial_ids=(trial_id,),
    )
    assert classified == {trial_id: FilesystemEvidence("invalid", PLACEHOLDER, False)}


# --------------------------------------------------------------------------
# 6. the shim end of the rotation receipt
# --------------------------------------------------------------------------


async def test_r4b_rotation_success_records_the_freshly_installed_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shim's record names the directory rotation installed, not the agent's.

    This drives the real registered Harbor verification hook over a real tree,
    so what is asserted is the artifact a launched run actually leaves behind.
    The inode comparison is the point: the agent-written directory and the
    directory the verifier runs in are two different objects, and the receipt
    must name the second one.
    """
    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    trial_id = UUID("11111111-2222-4333-8444-555555555555")
    event, verifier_dir, agent_bytes = _verification_event(
        harbor_output, trial_name="user-controlled-alpha", trial_id=trial_id
    )
    agent_scope_inode = verifier_dir.stat().st_ino

    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks
    await callback(event)
    await plugin.on_job_end(None)

    receipt = state_path / f"rotation-status-{trial_id}.json"
    metadata = receipt.lstat()
    assert stat.S_ISREG(metadata.st_mode)
    assert stat.S_IMODE(metadata.st_mode) == 0o600
    assert metadata.st_nlink == 1
    assert metadata.st_uid == os.geteuid()

    rotated_inode = verifier_dir.stat().st_ino
    assert rotated_inode != agent_scope_inode
    assert json.loads(receipt.read_bytes()) == {
        "format": "ge-harbor-verifier-rotation-v1",
        "trial_id": str(trial_id),
        "trial_name": "user-controlled-alpha",
        "quarantine_name": f"verifier-quarantine-{trial_id}",
        "verifier_device": verifier_dir.stat().st_dev,
        "verifier_inode": rotated_inode,
    }
    # The agent's bytes are in the quarantine, not in the scope the receipt names.
    quarantine = state_path / f"verifier-quarantine-{trial_id}"
    assert (quarantine / "reward-details.json").read_bytes() == agent_bytes
    assert list(verifier_dir.iterdir()) == []
    assert not (state_path / f"isolation-status-{trial_id}.json").exists()


async def test_r4b_rotation_failure_records_no_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rollback keeps R8's exact reason and leaves nothing to attest on.

    R8 already pins what a failed rotation does. What matters here is only the
    new artifact: the success record must be absent, because the run this models
    is one where the verifier scope was never replaced.
    """
    harbor_output = tmp_path / "harbor-output"
    harbor_output.mkdir()
    trial_id = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    event, verifier_dir, agent_bytes = _verification_event(
        harbor_output, trial_name="user-controlled-beta", trial_id=trial_id
    )
    state_path = tmp_path / "host-state"
    _private_plugin_state(state_path)
    plugin = shim.PlatformEvidencePlugin(state_path=str(state_path.resolve()))
    job = _HookJob()
    await plugin.on_job_start(job)
    [callback] = job.verification_callbacks

    real_rename = shim.os.rename
    replacement = state_path / f"verifier-replacement-{trial_id}"

    def failing_rename(source, destination, *args, **kwargs):
        if Path(source) == replacement:
            raise OSError(errno.ENOSPC, "scripted replacement installation failure")
        return real_rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(shim.os, "rename", failing_rename)
    await callback(event)
    await plugin.on_job_end(None)

    assert not (state_path / f"rotation-status-{trial_id}.json").exists()
    assert json.loads(
        (state_path / f"isolation-status-{trial_id}.json").read_bytes()
    ) == {"authority": "invalid", "reason": "verifier_isolation_unproven"}
    # R8's rollback contract is unchanged: the usable path is restored.
    assert (verifier_dir / "reward-details.json").read_bytes() == agent_bytes
