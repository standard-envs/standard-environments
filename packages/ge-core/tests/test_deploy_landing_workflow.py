"""The apex's coming-soon page deploys on merge: .github/workflows/deploy-landing.yml
and the landing/ package it runs."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-landing.yml"
LANDING = ROOT / "landing"


def _workflow() -> dict:
    document = yaml.safe_load(WORKFLOW.read_text())
    # YAML 1.1 reads the `on:` key as True.
    document["on"] = document.pop(True, document.get("on"))
    return document


def test_a_merge_touching_landing_deploys_it_and_nothing_else_does() -> None:
    push = _workflow()["on"]["push"]

    assert push["branches"] == ["main"]
    assert push["paths"] == ["landing/**"]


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
    assert "minimumReleaseAge: 20160" in (LANDING / "pnpm-workspace.yaml").read_text()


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


def test_a_run_behind_a_newer_landing_on_main_deploys_nothing() -> None:
    """Codex: runs in one concurrency group can start out of order, so an older run
    compares main's landing/ tree with its own and steps aside when they differ."""
    steps = _workflow()["jobs"]["deploy"]["steps"]
    guard, rest = steps[0], steps[1:]

    assert guard["id"] == "newest"
    assert 'git/trees/$1" --jq' in guard["run"] and '"landing"' in guard["run"]
    assert all(step["if"] == "steps.newest.outputs.deploy == 'true'" for step in rest)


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

    assert landing["cooldown"]["default-days"] == 14
