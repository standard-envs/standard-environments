"""Workflow contract and boolean gate tests for Deploy's sandbox-base job."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from sandbox_bake_test_support import (
    CP_A,
    NOW,
    FakeGcp,
    FakeHistory,
    commit_files,
    load_dispatcher,
    make_ctx,
    make_hosted,
    make_public,
    make_selected,
)

ROOT = Path(__file__).resolve().parents[3]
DEPLOY_WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"

EXPECTED_IF = (
    "!cancelled() && needs.pending.result == 'success'"
    " && (needs.build.result == 'success' || needs.build.result == 'skipped')"
    " && (needs.terraform.result == 'success' || needs.terraform.result == 'skipped')"
    " && ((github.event_name == 'workflow_dispatch' && needs.apply.result == 'success')"
    " || (github.event_name == 'workflow_run' && vars.DEPLOY_PAUSED != 'true'"
    " && (needs.apply.result == 'success' || needs.apply.result == 'skipped')"
    " && needs.pending.outputs.selected != ''))"
)


def _deploy_jobs() -> dict[str, Any]:
    """Load and return jobs mapping from .github/workflows/deploy.yml."""
    doc = yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8"))
    return dict(doc["jobs"])


def _eval_if(
    expr: str,
    *,
    cancelled: bool = False,
    pending: str = "success",
    build: str = "success",
    terraform: str = "success",
    apply: str = "success",
    event_name: str = "workflow_run",
    paused: str = "false",
    selected: str = '{"pair":{}}',
) -> bool:
    """Evaluate the Actions boolean expression against concrete job/event values."""
    py_expr = expr
    replacements = {
        "!cancelled()": "not cancelled",
        "needs.pending.result": "pending",
        "needs.build.result": "build",
        "needs.terraform.result": "terraform",
        "needs.apply.result": "apply",
        "github.event_name": "event_name",
        "vars.DEPLOY_PAUSED": "paused",
        "needs.pending.outputs.selected": "selected",
        "&&": "and",
        "||": "or",
    }
    for src, dst in replacements.items():
        py_expr = py_expr.replace(src, dst)
    env = {
        "cancelled": cancelled,
        "pending": pending,
        "build": build,
        "terraform": terraform,
        "apply": apply,
        "event_name": event_name,
        "paused": paused,
        "selected": selected,
    }
    return bool(eval(py_expr, {"__builtins__": {}}, env))


def test_sandbox_base_job_contract_permissions_token_scope_and_cleanup() -> None:
    """sandbox-base runs on Ubuntu, scopes the App token, and cleans .hosted."""
    jobs = _deploy_jobs()
    job = jobs["sandbox-base"]
    for name, other in jobs.items():
        needs = other.get("needs", [])
        if isinstance(needs, str):
            needs = [needs]
        assert "sandbox-base" not in needs, name
    assert job["runs-on"] == "ubuntu-latest"
    assert job["environment"] == {"name": "production", "deployment": False}
    assert job["concurrency"] == {
        "group": (
            "${{ github.event_name == 'workflow_dispatch' && "
            "'sandbox-base-rollback' || 'sandbox-base-dispatch' }}"
        ),
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert job["needs"] == ["pending", "build", "apply", "terraform"]
    assert job["continue-on-error"] == "${{ github.event_name == 'workflow_run' }}"
    assert job["permissions"] == {
        "actions": "read",
        "contents": "read",
        "deployments": "read",
        "id-token": "write",
    }

    steps = job["steps"]
    auth = next(s for s in steps if "google-github-actions/auth@" in s.get("uses", ""))
    assert auth["with"]["token_format"] == "access_token"
    reader = next(
        s for s in steps if "actions/create-github-app-token@" in s.get("uses", "")
    )
    assert reader["with"]["owner"] == "standard-envs"
    assert reader["with"]["repositories"] == "standard-environments-cloud"
    assert reader["with"]["permission-contents"] == "read"
    assert "permission-actions" not in reader["with"]
    assert "steps.plan.outputs.needs_checkout == 'true'" in reader["if"]
    hosted = next(
        s
        for s in steps
        if "actions/checkout@" in s.get("uses", "")
        and s.get("with", {}).get("path") == ".hosted"
    )
    assert hosted["with"]["persist-credentials"] is False
    assert hosted["with"]["ref"] == "${{ steps.plan.outputs.private_sha }}"
    verify = next(
        s for s in steps if "scripts/hosted_checkout.py verify" in s.get("run", "")
    )
    assert "git -C .hosted rev-parse HEAD" in verify["run"]
    cleanup = next(
        s
        for s in steps
        if 'rm -rf -- "${GITHUB_WORKSPACE:?}/.hosted"' in s.get("run", "")
    )
    assert "always()" in cleanup["if"]
    rollback = next(
        s
        for s in steps
        if "scripts/dispatch_sandbox_bake.py rollback" in s.get("run", "")
    )
    assert rollback["if"] == "github.event_name == 'workflow_dispatch'"
    require = next(
        s
        for s in steps
        if s.get("name") == "Require the configured production environment"
    )
    assert require["env"]["EVENT"] == "${{ github.event_name }}"
    assert 'if [ "$EVENT" = workflow_run ]; then' in require["run"]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        # Unpaused paired workflow_run runs when apply succeeds or skips (noop tick).
        ({}, True),
        ({"apply": "skipped", "build": "skipped", "terraform": "skipped"}, True),
        # Paused or public-only workflow_run never runs.
        ({"paused": "true"}, False),
        ({"selected": ""}, False),
        # Failed upstream dependencies or cancellation block workflow_run.
        ({"cancelled": True}, False),
        ({"pending": "failure"}, False),
        ({"build": "failure"}, False),
        ({"terraform": "failure"}, False),
        ({"apply": "failure"}, False),
        # Rollback runs even when paused and selected is empty, only if apply succeeded.
        ({"event_name": "workflow_dispatch", "paused": "true", "selected": ""}, True),
        (
            {
                "event_name": "workflow_dispatch",
                "paused": "false",
                "selected": "",
                "build": "skipped",
                "terraform": "skipped",
            },
            True,
        ),
        (
            {
                "event_name": "workflow_dispatch",
                "apply": "failure",
                "selected": "",
            },
            False,
        ),
        (
            {
                "event_name": "workflow_dispatch",
                "apply": "skipped",
                "selected": "",
            },
            False,
        ),
    ],
)
def test_sandbox_base_if_condition_boolean_truth_table(
    overrides: dict[str, Any], expected: bool
) -> None:
    """Assert exact sandbox-base if expression and boolean behavior across outcomes."""
    condition = re.sub(r"\s+", " ", _deploy_jobs()["sandbox-base"]["if"]).strip()
    assert condition == EXPECTED_IF
    assert _eval_if(condition, **overrides) is expected


def test_rollback_invalidates_intent_blocks_late_runs_and_resumes_on_newer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rollback clears desired, keeps owner, blocks <= watermark, and resumes newer."""
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "50")
    mod = load_dispatcher()
    pub, sha1 = make_public(tmp_path)
    sha2 = commit_files(pub, {"README.md": "c2\n"}, "p2")
    sha3 = commit_files(pub, {"README.md": "c3\n"}, "p3")
    _, priv, tree = make_hosted(tmp_path)
    s1 = make_selected(
        public_sha=sha1,
        private_sha=priv,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree,
    )
    s2 = make_selected(
        public_sha=sha2,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    s3 = make_selected(
        public_sha=sha3,
        private_sha=priv,
        release_id="102-1",
        run_number=12,
        recipe_tree=tree,
    )
    seed = {
        "schema": 1,
        "owner": "ge-sandbox-base-bake-running",
        "attempt": {"attempt_id": "101-1-a"},
        "desired": {
            "dispatch_id": "101-1-a",
            "public_sha": sha2,
            "run_number": 11,
            "release_id": "101-1",
        },
        "last_accepted": {"public_sha": sha2, "run_number": 11, "release_id": "101-1"},
        "last_confirmed": {"public_sha": sha1, "run_number": 10, "release_id": "100-1"},
    }
    deployer = {
        "schema": 1,
        "queued": seed["desired"],
        "last_accepted": seed.pop("last_accepted"),
        "last_confirmed": seed.pop("last_confirmed"),
    }
    gcp = FakeGcp(mod, state=seed, state_gen=4, deployer=deployer)
    hist1 = FakeHistory(success=(sha1, s1), newest=(sha1, s1))
    rb = mod.apply_rollback(
        rollback_raw=json.dumps(s1),
        bucket="test-bucket",
        gcp=gcp,
        history=hist1,
        repo_root=pub,
        now=NOW,
    )
    assert rb.outcome == "rollback_invalidated"
    assert gcp.patches == []
    assert "get_job" not in gcp.events
    assert "upload_input" not in gcp.events
    assert gcp.state is not None
    assert gcp.state["desired"] is None
    assert gcp.state["owner"] == "ge-sandbox-base-bake-running"
    assert gcp.deployer["rollback"]["watermark"]["public_sha"] == sha2
    assert gcp.deployer["queued"] is None
    assert gcp.state["attempt"] == {"attempt_id": "101-1-a"}

    gcp.state["owner"] = None
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "51")
    late = mod.plan_dispatch(
        selected_raw=json.dumps(s2),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist1,
        now=NOW,
    )
    assert late.outcome == "skipped" and "rollback-held" in late.reason

    monkeypatch.setenv("GITHUB_RUN_NUMBER", "52")
    newer = mod.plan_dispatch(
        selected_raw=json.dumps(s3),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(success=(sha3, s3), newest=(sha3, s3)),
        now=NOW,
    )
    assert newer.needs_checkout is True and newer.target is not None
    assert newer.target["public_sha"] == sha3


def test_unpaired_legacy_rollback_watermark_blocks_same_sha_paired_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpaired legacy SHA rollback holds delayed paired runs on the same SHA."""
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "50")
    mod = load_dispatcher()
    pub, sha1 = make_public(tmp_path)
    sha2 = commit_files(pub, {"README.md": "c2\n"}, "p2")
    _, priv, tree = make_hosted(tmp_path)
    legacy = {"commit": sha1, "control_plane": CP_A}
    gcp = FakeGcp(mod, state=None)
    hist_legacy = FakeHistory(success=(sha1, legacy), newest=(sha1, legacy))

    rb = mod.apply_rollback(
        rollback_raw=json.dumps(legacy),
        bucket="test-bucket",
        gcp=gcp,
        history=hist_legacy,
        repo_root=pub,
        now=NOW,
    )
    assert rb.outcome == "rollback_invalidated"
    assert gcp.patches == []
    assert "get_job" not in gcp.events
    assert "upload_input" not in gcp.events
    assert gcp.state is not None
    assert gcp.deployer["rollback"]["watermark"] == {"public_sha": sha1}

    monkeypatch.setenv("GITHUB_RUN_NUMBER", "51")
    paired_same = make_selected(
        public_sha=sha1,
        private_sha=priv,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree,
    )
    blocked = mod.plan_dispatch(
        selected_raw=json.dumps(paired_same),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist_legacy,
        now=NOW,
    )
    assert blocked.outcome == "skipped" and "rollback-held" in blocked.reason

    monkeypatch.setenv("GITHUB_RUN_NUMBER", "52")
    paired_newer = make_selected(
        public_sha=sha2,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    resumed = mod.plan_dispatch(
        selected_raw=json.dumps(paired_newer),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(success=(sha2, paired_newer), newest=(sha2, paired_newer)),
        now=NOW,
    )
    assert resumed.needs_checkout is True


def test_consecutive_rollbacks_preserve_higher_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second rollback to an older release never lowers the rollback watermark."""
    mod = load_dispatcher()
    pub, sha1 = make_public(tmp_path)
    _, priv, tree = make_hosted(tmp_path)
    s100 = make_selected(
        public_sha=sha1,
        private_sha=priv,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree,
    )
    s200 = make_selected(
        public_sha=sha1,
        private_sha=priv,
        release_id="200-1",
        run_number=20,
        recipe_tree=tree,
    )
    s300 = make_selected(
        public_sha=sha1,
        private_sha=priv,
        release_id="300-1",
        run_number=30,
        recipe_tree=tree,
    )
    gcp = FakeGcp(mod, state=None)
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "50")
    mod.apply_rollback(
        rollback_raw=json.dumps(s300),
        bucket="test-bucket",
        gcp=gcp,
        history=FakeHistory(success=(sha1, s300), newest=(sha1, s300)),
        repo_root=pub,
        now=NOW,
    )
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "51")
    mod.apply_rollback(
        rollback_raw=json.dumps(s100),
        bucket="test-bucket",
        gcp=gcp,
        history=FakeHistory(success=(sha1, s100), newest=(sha1, s100)),
        repo_root=pub,
        now=NOW,
    )
    assert gcp.state is not None
    assert gcp.patches == []
    assert "get_job" not in gcp.events
    assert "upload_input" not in gcp.events
    assert gcp.deployer["rollback"]["watermark"]["run_number"] == 30
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "52")
    delayed = mod.plan_dispatch(
        selected_raw=json.dumps(s200),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(success=(sha1, s100), newest=(sha1, s100)),
        now=NOW,
    )
    assert delayed.outcome == "skipped" and "rollback-held" in delayed.reason


def test_earlier_deploy_waiting_outside_release_history_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rollback also holds queued jobs with a newer Build than app history."""
    mod = load_dispatcher()
    pub, sha = make_public(tmp_path)
    hosted, private, tree = make_hosted(tmp_path)
    old = make_selected(public_sha=sha, private_sha=private, recipe_tree=tree)
    incoming = make_selected(
        public_sha=sha,
        private_sha=private,
        recipe_tree=tree,
        release_id="101-1",
        run_number=11,
    )
    hist = FakeHistory(success=(sha, old), newest=(sha, old))
    gcp = FakeGcp(mod)
    ctx = make_ctx(mod, pub)
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "50")
    mod.apply_rollback(
        rollback_raw=json.dumps(old),
        bucket=ctx.bucket,
        gcp=gcp,
        history=hist,
        repo_root=pub,
        now=NOW,
    )
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "49")
    args = dict(ctx=ctx, gcp=gcp, history=hist, now=NOW)
    held = mod.plan_dispatch(selected_raw=json.dumps(incoming), **args)
    assert held.outcome == "skipped" and "rollback-held" in held.reason
    target = {**mod.parse_selected_target(incoming), "source": "selected"}
    dispatch = mod.execute_dispatch(
        target_raw=json.dumps(target), hosted_root=hosted, **args
    )
    assert dispatch.outcome == "skipped"
    assert gcp.input_bytes is None and gcp.patches == []
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "51")
    assert mod.plan_dispatch(selected_raw=json.dumps(incoming), **args).needs_checkout


@pytest.mark.timeout(5)
@pytest.mark.parametrize("stage", ["upload", "handoff"])
def test_rollback_during_staging_prevents_publication(
    tmp_path: Path, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupt the automatic job before upload returns or during its handoff CAS."""
    mod = load_dispatcher()
    pub, sha = make_public(tmp_path)
    hosted, private, tree = make_hosted(tmp_path)
    sel = make_selected(public_sha=sha, private_sha=private, recipe_tree=tree)
    hist = FakeHistory(success=(sha, sel))
    gcp = FakeGcp(mod)
    ctx = make_ctx(mod, pub)
    upload, write = gcp.upload_input, gcp.write_state

    def rollback() -> None:
        """Run the rollback synchronously at the selected interleaving."""
        with monkeypatch.context() as rb:
            rb.setenv("GITHUB_RUN_NUMBER", "53")
            mod.apply_rollback(
                rollback_raw=json.dumps(sel),
                bucket=ctx.bucket,
                gcp=gcp,
                history=hist,
                repo_root=pub,
                now=NOW,
            )

    def interrupt_upload(bucket: str, payload: bytes) -> int:
        """Commit input and then invalidate this dispatch."""
        generation = upload(bucket, payload)
        rollback()
        return generation

    def interrupt_handoff(bucket: str, state: dict[str, Any], generation: int) -> int:
        """Interleave rollback between reading and publishing desired."""
        if state.get("desired"):
            monkeypatch.setattr(gcp, "write_state", write)
            rollback()
        return write(bucket, state, generation)

    monkeypatch.setenv("GITHUB_RUN_NUMBER", "52")
    if stage == "upload":
        monkeypatch.setattr(gcp, "upload_input", interrupt_upload)
    else:
        monkeypatch.setattr(gcp, "write_state", interrupt_handoff)
    target = {**mod.parse_selected_target(sel), "source": "selected"}
    outcome = mod.execute_dispatch(
        target_raw=json.dumps(target),
        hosted_root=hosted,
        ctx=ctx,
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert outcome.outcome == "skipped"
    assert gcp.patches == []
    assert gcp.state is not None and gcp.state["desired"] is None
    assert "rollback" in gcp.deployer
    assert gcp.deployer["rollback"]["run_number"] == 53
    assert gcp.deployer["dispatched"]["rolled_back"] is True
