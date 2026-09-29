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
    assert job["env"]["CLOUDFLARE_API_TOKEN"] == "${{ secrets.CLOUDFLARE_API_TOKEN }}"
    assert _workflow()["permissions"] == {"contents": "read"}


def test_the_deploy_runs_the_wrangler_the_lockfile_pins() -> None:
    runs = [step.get("run", "") for step in _workflow()["jobs"]["deploy"]["steps"]]
    pinned = json.loads((LANDING / "package.json").read_text())["devDependencies"]

    assert "corepack pnpm install --frozen-lockfile" in runs
    assert "corepack pnpm exec wrangler deploy" in runs
    assert f"version: {pinned['wrangler']}" in (LANDING / "pnpm-lock.yaml").read_text()
    assert "minimumReleaseAge: 20160" in (LANDING / "pnpm-workspace.yaml").read_text()


def test_the_worker_serves_the_apex_as_its_custom_domain() -> None:
    config = (LANDING / "wrangler.jsonc").read_text()

    assert '"name": "ge-coming-soon"' in config
    assert '{ "pattern": "general-environments.ai", "custom_domain": true }' in config
