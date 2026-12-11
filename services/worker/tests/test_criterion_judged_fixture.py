"""G1/G2 provenance and semantic guards for the ticket-106 judged capture."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import stat
import subprocess
import sys
from pathlib import Path
from uuid import UUID

from reference_receipt_stager import (
    FORMAT,
    ReferenceRunBinding,
    hmac_test_vector,
    stage_reference_run,
)

from ge_cli_core.harbor.pin import HARBOR_PINNED_VERSION, harbor_pin

BASE_SHA = "f327d14c20f290c4fa50ca3f763250587904caf9"
FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1"
REPO = Path(__file__).resolve().parents[3]


def test_g1_base_ge_core_import_does_not_require_harbor() -> None:
    program = f"""import builtins, sys
sys.path.insert(0, {str(REPO / "packages/ge-core/src")!r})
original = builtins.__import__
def blocked(name, *args, **kwargs):
    if name == "harbor" or name.startswith("harbor."):
        raise ModuleNotFoundError(name)
    return original(name, *args, **kwargs)
builtins.__import__ = blocked
import ge_core
assert ge_core.__file__.startswith({str(REPO)!r})
"""
    subprocess.run([sys.executable, "-I", "-c", program], check=True)


def test_g2_manifest_binds_exact_source_lock_and_dependencies() -> None:
    manifest = _manifest()
    assert manifest["base_sha"] == BASE_SHA
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", BASE_SHA, "HEAD"],
        cwd=REPO,
        check=True,
    )
    assert manifest["ge_criteria_git_tree"] == _git(
        "rev-parse", f"{BASE_SHA}:packages/ge-criteria"
    )
    assert manifest["versions"] == {
        "harbor": "0.21.0",
        "ge-criteria": "0.2.0",
        "harbor-rewardkit": "0.1.7",
        "litellm": "1.97.0",
    }
    # The capture remains immutable evidence from its recorded 0.21 source tree;
    # the current runtime is independently pinned and must not rewrite history.
    assert importlib.metadata.version("harbor") == HARBOR_PINNED_VERSION
    assert importlib.metadata.version("litellm") == "1.109.0"
    # harbor-rewardkit ships from the same fork commit as harbor, so it moves with it:
    # the runtime install must be the commit ge-core pins, whatever its version reads.
    installed = json.loads(
        importlib.metadata.distribution("harbor-rewardkit").read_text("direct_url.json")
        or "{}"
    )
    assert installed.get("vcs_info", {}).get("commit_id") == harbor_pin().commit
    for package, expected in manifest["versions"].items():
        if package in {"harbor", "harbor-rewardkit", "litellm"}:
            continue
        assert importlib.metadata.version(package) == expected

    captured_sources = {
        "services/worker/tests/capture_criterion_fixture.py",
        "services/worker/tests/local_openai_judge.py",
        "services/worker/tests/reference_receipt_stager.py",
    }
    source_sha256 = manifest["source_sha256"]
    assert set(source_sha256) == {*captured_sources, "uv.lock"}
    for relative in captured_sources:
        assert _sha256(REPO / relative) == source_sha256[relative]

    captured_lock_sha256 = hashlib.sha256(
        _git_bytes("show", f"{BASE_SHA}:uv.lock")
    ).hexdigest()
    assert source_sha256["uv.lock"] == captured_lock_sha256
    assert manifest["uv_lock_sha256"] == captured_lock_sha256


def test_g2_every_captured_and_derived_artifact_is_immutable() -> None:
    manifest = _manifest()
    actual = {
        path.relative_to(FIXTURE).as_posix(): _sha256(path)
        for path in sorted(FIXTURE.rglob("*"))
        if path.is_file() and path.name != "manifest.json"
    }
    assert actual == manifest["artifact_sha256"]
    assert not [path for path in FIXTURE.rglob("*") if path.is_symlink()]


def test_g2_recovery_capture_preserves_real_rewardkit_list_semantics() -> None:
    scenario = _manifest()["scenarios"]["recovery"]
    trial = FIXTURE / "recovery" / scenario["trial_name"]
    reward = json.loads((trial / "verifier/reward.json").read_text())
    details = json.loads((trial / "verifier/reward-details.json").read_text())
    errors = json.loads((trial / "verifier/reward-errors.json").read_text())

    assert reward == {"quality": 0.25, "real_zero": 0.0}
    assert errors == {}
    assert isinstance(details["quality"], list)
    assert len(details["quality"]) == 2
    criteria = [
        criterion
        for component in details["quality"]
        for criterion in component["criteria"]
    ]
    assert {row["id"] for row in criteria} == {
        "quality-recovered",
        "quality-evidence",
        "quality-empty-agent",
    }
    assert {row["weight"] for row in criteria} == {1.0, 2.0, 4.0}
    recovered = next(
        component
        for component in details["quality"]
        if any(row["id"] == "quality-recovered" for row in component["criteria"])
    )
    assert recovered["attempts"] == 3
    assert all(row["reasoning"] for row in recovered["criteria"])
    empty_agent = next(
        component
        for component in details["quality"]
        if any(row["id"] == "quality-empty-agent" for row in component["criteria"])
    )
    assert empty_agent["attempts"] == 0
    assert empty_agent["criteria"][0]["value"] == 0.0
    assert "No agent evidence was produced" in empty_agent["criteria"][0]["reasoning"]
    real_zero = details["real_zero"]
    assert real_zero["attempts"] == 1
    assert real_zero["criteria"][0]["id"] == "real-zero"
    assert real_zero["criteria"][0]["value"] == 0.0
    assert real_zero["criteria"][0].get("error") is None
    assert real_zero["criteria"][0]["reasoning"]
    assert scenario["judge_log"]["counts"] == {
        "gpt-5-mini": 3,
        "gpt-5-nano": 1,
    }
    assert all(event["unexpected"] is None for event in scenario["judge_log"]["events"])


def test_g2_terminal_error_has_no_contradictory_numeric_dimension() -> None:
    scenario = _manifest()["scenarios"]["terminal_error"]
    trial = FIXTURE / "terminal_error" / scenario["trial_name"]
    reward = json.loads((trial / "verifier/reward.json").read_text())
    details = json.loads((trial / "verifier/reward-details.json").read_text())
    errors = json.loads((trial / "verifier/reward-errors.json").read_text())

    assert "empty" not in reward
    assert details["empty"]["attempts"] == 3
    assert details["empty"]["criteria"] == []
    assert errors["empty"]["status"] == "errored"
    assert errors["empty"]["attempts"] == 3
    assert scenario["judge_log"]["counts"] == {"gpt-5": 3}


def test_g2_harbor_execution_evidence_is_complete_and_secret_free() -> None:
    manifest = _manifest()
    for name, scenario in manifest["scenarios"].items():
        trial = FIXTURE / name / scenario["trial_name"]
        result = json.loads((trial / "result.json").read_text())
        json.loads((trial / "config.json").read_text())
        assert (trial / "trial.log").read_text().strip()
        assert (trial / "verifier/test-stdout.txt").is_file()
        assert result["agent_info"]["name"] == "nop"
        assert result["agent_result"] is not None
        assert scenario["agent_files"] == []
        assert not (trial / "agent").exists()
        for artifact in trial.rglob("*"):
            if artifact.is_file():
                assert b"sk-local-ticket-106-capture" not in artifact.read_bytes()

    recovery = manifest["scenarios"]["recovery"]
    recovery_result = json.loads(
        (FIXTURE / "recovery" / recovery["trial_name"] / "result.json").read_text()
    )
    terminal = manifest["scenarios"]["terminal_error"]
    terminal_result = json.loads(
        (
            FIXTURE / "terminal_error" / terminal["trial_name"] / "result.json"
        ).read_text()
    )
    assert recovery_result["exception_info"] is None
    assert terminal_result["exception_info"] is None


def test_g2_no_reward_capture_is_a_real_harbor_void() -> None:
    scenario = _manifest()["scenarios"]["no_reward"]
    trial_result = json.loads(
        (FIXTURE / "no_reward" / scenario["trial_name"] / "result.json").read_text()
    )
    assert trial_result["verifier_result"] is None
    assert trial_result["exception_info"]["exception_type"] == (
        "RewardFileNotFoundError"
    )
    assert scenario["present_sidecars"] == []
    assert set(scenario["absent_sidecars"]) == {
        "reward.json",
        "reward-details.json",
        "reward-errors.json",
    }


def test_g2_reference_stager_has_frozen_vector_and_independent_envelope(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    assert manifest["reference_envelope"]["format"] == FORMAT
    assert manifest["reference_envelope"]["hmac_test_vector"] == hmac_test_vector()

    destination = tmp_path / "stage"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    recovery = json.loads((FIXTURE / "recovery/result.json").read_text())
    binding = ReferenceRunBinding(
        platform_job_id=UUID("11111111-1111-1111-1111-111111111111"),
        harbor_job_id=UUID(recovery["id"]),
        output_device=identity.st_dev,
        output_inode=identity.st_ino,
        launch_nonce=UUID("22222222-2222-2222-2222-222222222222"),
    )
    staged = stage_reference_run(
        capture=FIXTURE / "recovery",
        destination=destination,
        binding=binding,
        hmac_key=bytes(range(32)),
    )

    assert staged.output_dir == output
    assert staged.platform_job_id == binding.platform_job_id
    assert stat.S_IMODE(staged.runtime_state_path.parent.stat().st_mode) == 0o700
    for path in staged.runtime_state_path.parent.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert _sha256(output / "result.json") == _sha256(FIXTURE / "recovery/result.json")


def _manifest() -> dict:
    return json.loads((FIXTURE / "manifest.json").read_text())


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, text=True, capture_output=True, check=True
    ).stdout.strip()


def _git_bytes(*args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, check=True
    ).stdout


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
