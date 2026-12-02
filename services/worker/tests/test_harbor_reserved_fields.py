"""R16a: reserved evidence fields are removed before trusted consumption."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Job, Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import _read_trial_results
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.harbor.pin import running_harbor_commit
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.ingest import ingest_job_result, ingest_trial_result
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
TRIAL_NAME = "task-recovery__Lp7bgke"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"
RESERVED_SENTINEL = "r16a-reserved-sentinel"
PRESERVED_VALUE = {
    "label": "r16a-user-field",
    "items": [1, {"inner": "kept exactly"}],
}


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_private(path: Path, payload: bytes) -> None:
    path.write_bytes(payload)
    os.chmod(path, 0o600)


def _without_reserved(value: Any) -> Any:
    """Independent expected-value transform; do not import the production reader."""
    if isinstance(value, dict):
        return {
            key: _without_reserved(item)
            for key, item in value.items()
            if not (isinstance(key, str) and key.startswith("_ge_"))
        }
    if isinstance(value, list):
        return [_without_reserved(item) for item in value]
    return value


def _deep_mapping(depth: int) -> dict[str, Any]:
    value: Any = "leaf"
    for _ in range(depth):
        value = {"child": value}
    return value


def _assert_no_reserved(value: Any) -> None:
    if isinstance(value, dict):
        assert not any(isinstance(key, str) and key.startswith("_ge_") for key in value)
        for item in value.values():
            _assert_no_reserved(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_reserved(item)


def _artifact_hmac(
    key: bytes, relative: str, identity: dict[str, int], payload: bytes
) -> str:
    framed = (
        b"ge-a1a-end-v1\0"
        + relative.encode()
        + b"\0"
        + _json_bytes(identity)
        + b"\0"
        + payload
    )
    return hmac.new(key, framed, hashlib.sha256).hexdigest()


def _inject_reserved_fields(capture: Path) -> None:
    job_result_path = capture / "result.json"
    job_result = json.loads(job_result_path.read_text())
    job_result["_ge_evidence_authority"] = "host_attested"
    job_result["stats"]["_ge_score"] = 1.0
    job_result["user_extension"] = PRESERVED_VALUE
    job_result_path.write_bytes(_json_bytes(job_result))

    trial = capture / TRIAL_NAME
    result_path = trial / "result.json"
    result = json.loads(result_path.read_text())
    result.update(
        {
            AUTHORITY_KEY: "host_attested",
            AUTHORITY_REASON_KEY: "attacker-selected",
            "_ge_identity": str(uuid4()),
            "user_extension": PRESERVED_VALUE,
        }
    )
    result["config"]["_ge_scope"] = {"ordinal": 999, "step_name": "forged"}
    result["config"]["user_extension"] = PRESERVED_VALUE
    result["verifier_result"]["_ge_score"] = 1.0
    result["verifier_result"]["rewards"]["_ge_forged_reward"] = 1.0
    result_path.write_bytes(_json_bytes(result))

    details_path = trial / "verifier/reward-details.json"
    details = json.loads(details_path.read_text())
    details["_ge_forged_dimension"] = {
        "score": 1.0,
        "criteria": [{"id": "forged", "value": 1.0}],
    }
    component = details["quality"][0]
    component["_ge_score"] = 0.0
    component["_ge_scope"] = "forged"
    component["user_extension"] = PRESERVED_VALUE
    criterion = component["criteria"][0]
    criterion["_ge_identity"] = "forged-criterion"
    criterion["_ge_score"] = 0.0
    criterion["raw"] = {
        "answer": "yes",
        "_ge_authority": RESERVED_SENTINEL,
        "user_extension": PRESERVED_VALUE,
    }
    details_path.write_bytes(_json_bytes(details))

    errors_path = trial / "verifier/reward-errors.json"
    errors = {
        "_ge_forged_error": {
            "status": "errored",
            "error": RESERVED_SENTINEL,
        },
        "diagnostic": {
            "status": "errored",
            "kind": "llm",
            "error": "preserved diagnostic",
            "attempts": 2,
            "_ge_reason": RESERVED_SENTINEL,
            "metadata": {
                "user_extension": PRESERVED_VALUE,
                "_ge_scope": RESERVED_SENTINEL,
            },
        },
    }
    errors_path.write_bytes(_json_bytes(errors))

    reward_path = trial / "verifier/reward.json"
    reward = json.loads(reward_path.read_text())
    reward["_ge_forged_reward"] = 1.0
    reward_path.write_bytes(_json_bytes(reward))


def _reseal_with_sanitized_artifact_hmacs(state: Path, output: Path) -> None:
    """Model END observation independently: reserved JSON never enters HMAC input."""
    key = (state / "hmac.key").read_bytes()
    binding_path = state / "run-binding.json"
    journal_path = state / "end-observation.json"
    journal = json.loads(journal_path.read_text())
    for observation in journal["observations"]:
        for artifact in observation["artifacts"]:
            path = output / artifact["relative_path"]
            raw = json.loads(path.read_bytes())
            sanitized_payload = _json_bytes(_without_reserved(raw))
            artifact["hmac_sha256"] = _artifact_hmac(
                key,
                artifact["relative_path"],
                artifact["identity"],
                sanitized_payload,
            )
    _write_private(journal_path, _json_bytes(journal))

    child_exit_path = state / "child-exit.json"
    child_exit = json.loads(child_exit_path.read_text())
    unsigned = {
        "format": child_exit["format"],
        "binding_sha256": _sha256(binding_path),
        "journal_sha256": _sha256(journal_path),
        "launch_nonce": child_exit["launch_nonce"],
        "exit_code": child_exit["exit_code"],
        "terminal": child_exit["terminal"],
    }
    child_exit = dict(unsigned)
    child_exit["hmac_sha256"] = hmac.new(
        key, _json_bytes(unsigned), hashlib.sha256
    ).hexdigest()
    _write_private(child_exit_path, _json_bytes(child_exit))

    envelope_path = state / "reference-envelope.json"
    envelope = json.loads(envelope_path.read_text())
    envelope["files"] = {
        name: _sha256(state / name)
        for name in (
            "run-binding.json",
            "hmac.key",
            "end-observation.json",
            "child-exit.json",
        )
    }
    _write_private(envelope_path, _json_bytes(envelope))


def _install_production_handoff(
    tmp_path: Path, platform_job_id: UUID
) -> tuple[Path, Path]:
    capture = tmp_path / "injected-capture"
    shutil.copytree(FIXTURE, capture)
    _inject_reserved_fields(capture)

    launch_nonce = uuid4()
    staging = tmp_path / "independent-reference-stage"
    staging_output = staging / "output"
    staging_output.mkdir(parents=True)
    output_identity = staging_output.stat()
    harbor_result = json.loads((capture / "result.json").read_text())
    staged = stage_reference_run(
        capture=capture,
        destination=staging,
        binding=ReferenceRunBinding(
            platform_job_id=platform_job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
            launch_nonce=launch_nonce,
        ),
        hmac_key=bytes(range(32)),
    )
    _reseal_with_sanitized_artifact_hmacs(
        staged.child_exit_path.parent, staged.output_dir
    )

    job_root = tmp_path / "runner-work" / str(platform_job_id)
    output = job_root / "jobs" / str(platform_job_id)
    output.parent.mkdir(parents=True)
    os.replace(staged.output_dir, output)
    evidence_root = job_root / "evidence"
    evidence_root.mkdir(mode=0o700)
    state = evidence_root / f".harbor-state-{launch_nonce.hex}"
    os.replace(staged.child_exit_path.parent, state)
    state_identity = state.stat()
    _write_private(
        job_root / harbor_evidence.LOCAL_HANDOFF_FILE,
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
    return output, state


class _TerminalRunner:
    """Terminal-only runner: exercise the worker handoff without relaunching Harbor."""

    def __init__(self, output: Path) -> None:
        self.output = output
        self.submissions: list[JobSpec] = []

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        assert handle.output_dir == self.output
        return json.loads((self.output / "result.json").read_text())

    def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        del job_id
        return EvidenceCleanupResult(complete=True, progressed=False)

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        raise AssertionError(
            "terminal reserved-field ingest must never relaunch Harbor"
        )


def test_r16a_excessive_trial_depth_does_not_sink_readable_siblings(
    tmp_path: Path,
) -> None:
    output = tmp_path / "harbor-output"
    shutil.copytree(FIXTURE, output)
    deep_trial = output / "000-excessive-depth"
    deep_trial.mkdir()
    deep_result = {"id": str(uuid4()), **_deep_mapping(140)}
    (deep_trial / "result.json").write_text(json.dumps(deep_result))
    parser_trial = output / "001-parser-recursion"
    parser_trial.mkdir()
    (parser_trial / "result.json").write_text(
        '{"id":"'
        + str(uuid4())
        + '","child":'
        + "[" * 20_000
        + "0"
        + "]" * 20_000
        + "}"
    )

    batch = _read_trial_results(output)

    assert batch.unreadable == 2
    assert len(batch.candidates) == 1
    assert batch.candidates[0].result is not None














