"""The apex's coming-soon page deploys on merge: .github/workflows/deploy-landing.yml
and the landing/ package it runs."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-landing.yml"
LANDING = ROOT / "landing"


def _workflow() -> dict:
    document = yaml.safe_load(WORKFLOW.read_text())
    # YAML 1.1 reads the `on:` key as True.
    document["on"] = document.pop(True, document.get("on"))
    return document


def test_only_the_public_site_and_shared_inputs_trigger_deploy() -> None:
    """An owner merge touching a build input can start the landing deploy."""
    push = _workflow()["on"]["push"]

    assert push["branches"] == ["main"]
    assert push["paths"] == [
        "landing/**",
        "services/api/src/ge_api/docs_public.json",
        "web/src/lib/public-docs.ts",
        "web/src/lib/analytics-consent.ts",
        "web/src/lib/tag-manager.ts",
    ]


@pytest.mark.parametrize(
    "path",
    [
        "landing/README.md",
        "okf/runbooks/main-vm.md",
        "okf/adrs/adr-0112-analytics-consent-choice.md",
    ],
)
def test_landing_analytics_settings_document_the_manual_dispatch(path: str) -> None:
    """Give operators the trigger that publishes a changed build-time setting."""
    assert "workflow_dispatch" in _workflow()["on"]
    instructions = " ".join((ROOT / path).read_text().split())
    assert "manually dispatch **Deploy landing** on `main`" in instructions


def test_only_the_owner_on_main_deploys_with_the_landing_token() -> None:
    job = _workflow()["jobs"]["deploy"]

    # The owner's actor id, as Deploy and Migrate database admit it.
    assert (
        job["if"] == "github.ref == 'refs/heads/main' && github.actor_id == '130847618'"
    )
    assert job["environment"] == "landing"
    # The token reaches wrangler deploy only, never install, check or build.
    holders = [
        s.get("name")
        for s in job["steps"]
        if "CLOUDFLARE_API_TOKEN" in s.get("env", {})
    ]
    assert holders == ["Deploy the Worker and its apex custom domain"]
    assert "CLOUDFLARE_API_TOKEN" not in job.get("env", {})
    deploy = next(s for s in job["steps"] if s.get("name") == holders[0])
    assert (
        deploy["env"]["CLOUDFLARE_API_TOKEN"] == "${{ secrets.CLOUDFLARE_API_TOKEN }}"
    )
    assert _workflow()["permissions"] == {"contents": "read"}


def test_the_deploy_runs_the_wrangler_the_lockfile_pins() -> None:
    runs = [step.get("run", "") for step in _workflow()["jobs"]["deploy"]["steps"]]
    pinned = json.loads((LANDING / "package.json").read_text())["devDependencies"]

    assert "pnpm install --frozen-lockfile" in runs
    assert "pnpm exec wrangler deploy" in runs
    assert f"version: {pinned['wrangler']}" in (LANDING / "pnpm-lock.yaml").read_text()
    assert "minimumReleaseAge: 10080" in (LANDING / "pnpm-workspace.yaml").read_text()


def test_the_worker_serves_the_apex_as_its_custom_domain() -> None:
    config = (LANDING / "wrangler.jsonc").read_text()

    assert '"name": "se-landing"' in config
    assert '{ "pattern": "standardenvs.com", "custom_domain": true }' in config


def test_node_and_pnpm_come_from_the_repo_pins_not_the_runner_image() -> None:
    """Codex: corepack is not bundled with every Node the hosted image may carry."""
    steps = _workflow()["jobs"]["deploy"]["steps"]
    uses = {step.get("uses", "").split("@")[0]: step for step in steps}
    package = json.loads((LANDING / "package.json").read_text())

    assert uses["actions/setup-node"]["with"]["node-version-file"] == ".nvmrc"
    pnpm = uses["pnpm/action-setup"]["with"]["version"]
    assert f"pnpm@{pnpm}" == package["packageManager"]
    assert not any("corepack" in step.get("run", "") for step in steps)


def test_deploy_steps_run_only_after_the_latest_inputs_check() -> None:
    """The newest-input guard controls every install, build and deploy step."""
    steps = _workflow()["jobs"]["deploy"]["steps"]
    guard, rest = steps[0], steps[1:]

    assert guard["id"] == "newest"
    assert all(step["if"] == "steps.newest.outputs.deploy == 'true'" for step in rest)


@pytest.mark.parametrize(
    ("newer_input", "deploy"),
    [
        ("", True),
        ("landing", False),
        ("services/api/src/ge_api/docs_public.json", False),
        ("web/src/lib/public-docs.ts", False),
        ("web/src/lib/analytics-consent.ts", False),
        ("web/src/lib/tag-manager.ts", False),
    ],
)
def test_landing_compare_skips_only_when_a_build_input_changed(
    tmp_path: Path, newer_input: str, deploy: bool
) -> None:
    """Run the deploy decision with an input's newer object ID at main."""
    workflow = _workflow()
    step = next(
        step
        for step in workflow["jobs"]["deploy"]["steps"]
        if step.get("id") == "newest"
    )
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
for argument in "$@"; do
  case "$argument" in
    site=*|docs_public=*|public_docs=*|consent=*|tags=*)
      if [[ "${argument#*=}" == "main:$NEWER_INPUT" ]]; then
        printf 'new\\n'
      else
        printf 'old\\n'
      fi
      ;;
  esac
done
"""
    )
    gh.chmod(0o755)
    output = tmp_path / "output"
    sources = {
        name: value for name, value in step["env"].items() if name.endswith("_SOURCE")
    }
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "NEWER_INPUT": newer_input,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "test/site",
        "GITHUB_REPOSITORY_OWNER": "test",
        "GITHUB_SHA": "previous",
        **sources,
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]], env=env, capture_output=True, text=True, timeout=1
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text() == f"deploy={str(deploy).lower()}\n"


def test_landing_compare_queries_and_filters_every_build_input() -> None:
    """Guard against dropping any input from the GraphQL query or --jq comparison."""
    step = next(
        step
        for step in _workflow()["jobs"]["deploy"]["steps"]
        if step.get("id") == "newest"
    )
    run = step["run"]
    expected = {
        "site": "landing",
        "docs_public": "$DOCS_PUBLIC_SOURCE",
        "public_docs": "$PUBLIC_DOCS_SOURCE",
        "consent": "$CONSENT_SOURCE",
        "tags": "$TAG_MANAGER_SOURCE",
    }
    for alias, target in expected.items():
        assert f'-f {alias}="$1:{target}"' in run
        assert f"{alias}: object(expression: ${alias}) {{ oid }}" in run
    jq_entries = ", ".join(f".{alias}.oid" for alias in expected)
    assert f"--jq '.data.repository | [{jq_entries}]'" in run


def test_dependabot_keeps_the_landing_package_current() -> None:
    """Codex: dependabot watched only /web, so the deploy CLI would age silently."""
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    # The zero group lists /landing beside web and services/zero, and Dependabot takes
    # a directory in one entry only, so either spelling counts.
    (landing,) = [
        u
        for u in config["updates"]
        if u["package-ecosystem"] == "npm"
        and "/landing" in [u.get("directory"), *u.get("directories", [])]
    ]

    assert landing["cooldown"]["default-days"] == 7
