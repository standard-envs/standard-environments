from dataclasses import replace

from alert_triage.targets import load_target
from at_support import GRAPH

TARGET = load_target(GRAPH / "targets/general-environments.toml")


def test_the_general_environments_row_loads():
    """The general environments row loads."""
    assert TARGET.repo == "davidbzyk/general-environments"
    assert TARGET.branch_prefix == "bot/"
    assert TARGET.runbook == "okf/runbooks/aikido-findings.md"


def test_the_smoke_row_is_the_general_environments_row_on_the_scratch_copy():
    """The smoke row is the general environments row on the scratch copy."""
    smoke = load_target(GRAPH / "targets/ge-smoke-target.toml")
    assert smoke.repo == "davidbzyk/ge-smoke-target"
    assert smoke.remote == "https://github.com/davidbzyk/ge-smoke-target.git"
    assert replace(smoke, repo=TARGET.repo, remote=TARGET.remote) == TARGET


def test_general_environments_gate_can_run_its_terraform_contract():
    """A fix touching Terraform makes the hook run `mise exec -- terraform`: the plugin
    image ships a pinned, checksummed `mise`, and the row trusts the repo's `mise.toml`
    before the gate, so mise installs the pinned Terraform (Greptile, PR 1773)."""
    import re
    from pathlib import Path

    from alert_triage.targets import load_target
    from at_support import GRAPH

    dockerfile = (Path(__file__).resolve().parents[4] / "images/plugin-run/Dockerfile").read_text()
    version = re.search(r"^ARG MISE_VERSION=(\S+)$", dockerfile, re.M)
    digest = re.search(r"^ARG MISE_SHA256=([0-9a-f]{64})$", dockerfile, re.M)
    assert version and digest
    assert '"${MISE_SHA256}  /opt/fetch/mise.tgz" | sha256sum -c -' in dockerfile
    assert "install -m 0755 /opt/fetch/mise/bin/mise /usr/local/bin/mise" in dockerfile
    target = load_target(GRAPH / "targets/general-environments.toml")
    assert "mise trust" in target.gate_setup
