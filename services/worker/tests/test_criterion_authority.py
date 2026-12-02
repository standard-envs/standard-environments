"""R4a: supported verifier artifacts stay fail-closed before trust activation."""

from __future__ import annotations

import shutil
from pathlib import Path

from ge_api.services.results import (
    _read_trial_results,
)

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1"
RECOVERY = FIXTURE / "recovery"
FORGED_CRITERION_ID = "agent-preseeded-forged-criterion"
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
