"""R4a: supported verifier artifacts stay fail-closed before trust activation."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import cast, get_args
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import (
    _read_trial_results,
    _TrialCandidate,
    _TrialEvidence,
    ingest_job_result,
    ingest_trial_result,
)
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.harbor.evidence import UNPROVEN_EVIDENCE_REASONS, EvidenceInvalidReason
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1"
RECOVERY = FIXTURE / "recovery"
FORGED_CRITERION_ID = "agent-preseeded-forged-criterion"
FORGED_ERROR_DIMENSION = "agent-preseeded-forged-error"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"


def test_r4a_unbound_harbor_directory_retains_legacy_parsing(tmp_path: Path) -> None:
    """Ordinary external Harbor output keeps the merged sidecar parser."""
    capture = tmp_path / "ordinary-external-recovery"
    shutil.copytree(RECOVERY, capture)

    [candidate] = _read_trial_results(capture).candidates
    assert isinstance(candidate.result, dict)
    trial = candidate.result
    assert candidate.evidence.reward_details is not None

    criterion_ids = {
        criterion["id"]
        for component in candidate.evidence.reward_details["quality"]
        for criterion in component["criteria"]
    }
    assert criterion_ids >= {
        "quality-recovered",
        "quality-evidence",
        "quality-empty-agent",
    }
    assert trial["verifier_result"]["rewards"] == {
        "quality": 0.25,
        "real_zero": 0.0,
    }
    assert candidate.evidence.authority == "legacy_unverified"
    assert candidate.evidence.reason is None
    assert not any(key.startswith("_ge_") for key in trial)








