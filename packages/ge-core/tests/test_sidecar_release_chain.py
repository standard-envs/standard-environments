"""Release-chain sidecar behavior: immutable build and payload-bound launch."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"


def _workflow(path: Path) -> dict:
    """Parse one workflow file."""
    return yaml.safe_load(path.read_text())


def _load_deploy_decide():
    """Load deploy_decide for its deployable-path registry."""
    spec = importlib.util.spec_from_file_location(
        "deploy_decide", ROOT / "scripts" / "deploy_decide.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_build_images_publishes_an_immutable_egress_sidecar() -> None:
    """Build publishes a commit-tagged sidecar; no release tag is moved."""
    build = _workflow(WORKFLOWS / "build-images.yml")
    assert build["jobs"]["build"]["runs-on"] == ["self-hosted", "beast"]
    steps = build["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    (step,) = [
        step
        for step in steps
        if step.get("name") == "Build and push the egress sidecar"
    ]
    assert names.index("Build and push the egress sidecar") > names.index(
        "Build and push the release images for this commit"
    )
    assert "scripts/build_egress_sidecar_image.py" in step["run"]
    assert "scripts/retry_network.sh --stream" in step["run"]
    assert '--image-version "sha-${COMMIT}"' in step["run"]
    assert "set -euo pipefail" in step["run"]
    assert "continue-on-error" not in step
    assert "if" not in step


def test_deploy_installs_the_main_vm_release_watcher_before_releasing() -> None:
    """A merged ge-release.sh change reaches the running VM in the release chain."""
    deploy = _workflow(WORKFLOWS / "deploy.yml")
    steps = deploy["jobs"]["apply"]["steps"]
    names = [step.get("name") for step in steps]
    (step,) = [
        step
        for step in steps
        if step.get("name") == "Install the main VM's runtime files"
    ]
    assert names.index("Install the main VM's runtime files") < names.index(
        "Release to the main VM and wait for its report"
    )
    assert (
        step["if"] == "env.SUPERSEDED != 'true' && github.event_name == 'workflow_run'"
    )
    assert "scripts/install_main_vm_runtime.py" in step["run"]
    assert '"$MAIN_VM_INSTANCE"' in step["run"]
    assert '"$MAIN_VM_ZONE"' in step["run"]


def test_deploy_records_the_sidecar_digest_in_the_release() -> None:
    """The release payload carries the sidecar digest the launch path reads."""
    deploy = _workflow(WORKFLOWS / "deploy.yml")
    steps = deploy["jobs"]["build"]["steps"]
    (resolve,) = [
        step
        for step in steps
        if step.get("name") == "Resolve the egress sidecar digest"
    ]
    assert "harbor-egress-sidecar:sha-${COMMIT}" in resolve["run"]
    assert "Manifest.Digest" in resolve["run"]
    assert "scripts/retry_network.sh docker buildx imagetools inspect" in resolve["run"]
    (payload,) = [
        step for step in steps if step.get("name") == "Assemble the release payload"
    ]
    assert "--arg sidecar" in payload["run"]
    assert "sidecar: $sidecar" in payload["run"]
    assert payload["env"]["SIDECAR_REF"] == "${{ steps.sidecar.outputs.ref }}"
    assert "$SIDECAR_REF" in payload["run"]


def test_the_launch_path_reads_the_payload_sidecar() -> None:
    """api and worker take the release digest, falling back for old payloads."""
    compose = yaml.safe_load((ROOT / "infra/main-vm/compose.yaml").read_text())
    for name in ("api", "worker"):
        value = compose["services"][name]["environment"][
            "GE_GCPBATCH__EGRESS_SIDECAR_IMAGE"
        ]
        assert value.startswith("${GE_GCPBATCH__EGRESS_SIDECAR_IMAGE:-")
        assert "harbor-egress-sidecar:main" in value


def test_the_sidecar_builder_is_deployable() -> None:
    """A merge that changes only the sidecar builder still starts Build."""
    deployable = _load_deploy_decide().deployable
    assert deployable(["scripts/build_egress_sidecar_image.py"])
    assert deployable(["infra/main-vm/compose.yaml"])
    assert deployable(["infra/main-vm/ge-release.sh"])
    assert not deployable(["infra/main-vm/startup.sh"])


def test_paired_build_binds_the_sidecar_before_required_upload() -> None:
    """A paired deploy needs the Build's digest even on immutable tag reuse."""
    steps = _workflow(WORKFLOWS / "build-images.yml")["jobs"]["build"]["steps"]
    sidecar = next(
        s for s in steps if "build_egress_sidecar_image.py" in s.get("run", "")
    )
    record = next(s for s in steps if "harbor-egress-sidecar" in s.get("run", ""))
    upload = next(
        s for s in steps if s.get("with", {}).get("name") == "hosted-image-build"
    )
    assert steps.index(sidecar) < steps.index(record) < steps.index(upload)
    assert record["if"] == "needs.pending.outputs.pair != ''"
    assert upload["continue-on-error"] == "${{ needs.pending.outputs.pair == '' }}"
    assert upload["with"]["if-no-files-found"] == "error"
