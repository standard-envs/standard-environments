"""Unit tests for Cloud Run execution lock recovery and CAS races."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_bake_test_support import (
    CA_V1,
    CP_A,
    NOW,
    SHELL_A,
    FakeGcp,
    FakeHistory,
    commit_files,
    load_dispatcher,
    make_base_job,
    make_ctx,
    make_hosted,
    make_public,
    make_selected,
    run_git,
)


def test_active_owner_within_deadline_does_not_poll_and_queues_newer(
    tmp_path: Path,
) -> None:
    """Live owner within deadline makes zero execution GETs and preserves owner."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv1, tree1 = make_hosted(tmp_path)
    priv2 = commit_files(hosted, {"sandbox_image/install.sh": "v2\n"}, "r2")
    tree2 = run_git(hosted, "rev-parse", f"{priv2}:sandbox_image")
    req_iso = (NOW - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seed: dict[str, Any] = {
        "schema": 1,
        "owner": "ge-sandbox-base-bake-live1",
        "desired": {
            "dispatch_id": "100-1-live",
            "release_id": "100-1",
            "run_number": 10,
            "public_sha": pub_sha,
            "private_sha": priv1,
            "private_repository": "standard-envs/standard-environments-cloud",
            "control_plane": CP_A,
            "recipe_tree": tree1,
            "shell_digest": SHELL_A,
            "ca_key_version": CA_V1,
            "baker_version": 1,
            "input_generation": 10,
            "input_sha256": "1" * 64,
        },
        "dispatched": {
            "dispatch_id": "100-1-live",
            "status": "submitted",
            "requested_at": req_iso,
            "pre_patch_generation": "1",
            "pre_patch_latest_execution": "",
        },
    }
    dispatched = {**seed["desired"], **seed.pop("dispatched")}
    gcp = FakeGcp(
        mod, state=seed, state_gen=5, deployer={"schema": 1, "dispatched": dispatched}
    )
    sel1 = make_selected(
        public_sha=pub_sha,
        private_sha=priv1,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree1,
    )
    p_same = mod.plan_dispatch(
        selected_raw=json.dumps(sel1),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert (p_same.outcome, p_same.needs_checkout) == ("busy", False)
    assert gcp.exec_reads == []

    sel2 = make_selected(
        public_sha=pub_sha,
        private_sha=priv2,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree2,
    )
    p_new = mod.plan_dispatch(
        selected_raw=json.dumps(sel2),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert p_new.needs_checkout is True
    r_q = mod.execute_dispatch(
        target_raw=json.dumps(p_new.target),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert r_q.outcome == "queued"
    assert gcp.patches == [] and gcp.exec_reads == []
    assert gcp.input_bytes is None
    assert gcp.state is not None
    assert gcp.state["owner"] == "ge-sandbox-base-bake-live1"
    assert gcp.state["desired"] is None
    assert gcp.deployer["queued"]["private_sha"] == priv2
    assert gcp.deployer["dispatched"]["dispatch_id"] == "100-1-live"

    # Simulate interruption between persisting queued and clearing desired.
    gcp.state["desired"] = seed["desired"]
    repeat = mod.plan_dispatch(
        selected_raw=json.dumps(sel2),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert repeat.outcome == "busy"
    assert gcp.state["desired"] is None
    assert gcp.state["owner"] == "ge-sandbox-base-bake-live1"
    assert gcp.exec_reads == [] and not gcp.patches


def test_post_deadline_owner_recovery_requires_confirmed_terminal(
    tmp_path: Path,
) -> None:
    """Past deadline, single executions.get takes over terminal owner and keeps vm."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    tgt = json.dumps({**mod.parse_selected_target(sel), "source": "selected"})
    seed = {
        "schema": 1,
        "owner": "ge-sandbox-base-bake-dead1",
        "attempt": {"attempt_id": "100-1-old", "vm_name": "se-sbx-bake-old"},
        "dispatched": {
            "dispatch_id": "100-1-old",
            "status": "submitted",
            "requested_at": (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pre_patch_generation": "1",
            "pre_patch_latest_execution": "",
        },
    }

    gcp_live = FakeGcp(
        mod,
        state={k: v for k, v in seed.items() if k != "dispatched"},
        deployer={"schema": 1, "dispatched": seed["dispatched"]},
        state_gen=2,
        executions={"ge-sandbox-base-bake-dead1": {"runningCount": 1, "taskCount": 1}},
    )
    assert (
        mod.execute_dispatch(
            target_raw=tgt,
            hosted_root=hosted,
            ctx=make_ctx(mod, pub),
            gcp=gcp_live,
            history=FakeHistory(),
            now=NOW,
        ).outcome
        == "queued"
    )
    assert gcp_live.patches == []
    assert gcp_live.state is not None
    assert gcp_live.state["owner"] == "ge-sandbox-base-bake-dead1"

    gcp_err = FakeGcp(
        mod,
        state={k: v for k, v in seed.items() if k != "dispatched"},
        deployer={"schema": 1, "dispatched": seed["dispatched"]},
        state_gen=2,
        exec_error=mod.HttpStatusError(503, "unavailable"),
    )
    r_err = mod.plan_dispatch(
        selected_raw=json.dumps(sel),
        ctx=make_ctx(mod, pub),
        gcp=gcp_err,
        history=FakeHistory(),
        now=NOW,
    )
    assert (r_err.outcome, r_err.exit_code) == ("ambiguous", 1)

    gcp_term = FakeGcp(
        mod,
        state={k: v for k, v in seed.items() if k != "dispatched"},
        deployer={"schema": 1, "dispatched": seed["dispatched"]},
        state_gen=2,
        executions={
            "ge-sandbox-base-bake-dead1": {
                "completionTime": "2026-12-29T21:00:00Z",
                "failedCount": 1,
                "taskCount": 1,
            }
        },
    )
    r_term = mod.execute_dispatch(
        target_raw=tgt,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_term,
        history=FakeHistory(),
        now=NOW,
    )
    assert r_term.outcome == "accepted" and len(gcp_term.patches) == 1
    assert gcp_term.state is not None
    assert gcp_term.state["owner"] is None
    assert gcp_term.state["attempt"]["vm_name"] == "se-sbx-bake-old"


@pytest.mark.parametrize(
    ("job_kw", "status", "execs", "expected"),
    [
        (
            {"generation": "1", "observed": "1", "args": ["other"]},
            "staging",
            {},
            "accepted",
        ),
        (
            {"generation": "1", "observed": "1", "args": ["other"]},
            "submitting",
            {},
            "accepted",
        ),
        (
            {"generation": "2", "observed": "2", "term_state": "CONDITION_FAILED"},
            "submitting",
            {},
            "accepted",
        ),
        # Failed Cloud Run reconciliation keeps observedGeneration at prior gen.
        (
            {"generation": "2", "observed": "1", "term_state": "CONDITION_FAILED"},
            "submitting",
            {},
            "accepted",
        ),
        # Actively reconciling job stays busy even if prior terminalCondition failed.
        (
            {
                "generation": "2",
                "observed": "1",
                "term_state": "CONDITION_FAILED",
                "reconciling": True,
            },
            "submitting",
            {},
            "queued",
        ),
        (
            {
                "generation": "2",
                "observed": "2",
                "latest": {
                    "name": "ge-sandbox-base-bake-ex2",
                    "completionTime": "2026-12-29T21:55:00Z",
                    "completionStatus": "EXECUTION_FAILED",
                },
            },
            "submitted",
            {
                "ge-sandbox-base-bake-ex2": {
                    "completionTime": "2026-12-29T21:55:00Z",
                    "template": {"containers": [{"args": ["100-1-prev"]}]},
                }
            },
            "accepted",
        ),
        (
            {
                "generation": "2",
                "observed": "2",
                "latest": {
                    "name": "ge-sandbox-base-bake-other",
                    "completionTime": "2026-12-29T21:55:00Z",
                    "completionStatus": "EXECUTION_SUCCEEDED",
                },
            },
            "submitted",
            {
                "ge-sandbox-base-bake-other": {
                    "completionTime": "2026-12-29T21:55:00Z",
                    "template": {"containers": [{"args": ["manual-override"]}]},
                }
            },
            "ambiguous",
        ),
        (
            {"generation": "2", "observed": "1", "term_state": "CONDITION_RECONCILING"},
            "submitting",
            {},
            "queued",
        ),
        (
            {"generation": "2", "observed": "2", "term_state": "CONDITION_SUCCEEDED"},
            "submitted",
            {},
            "ambiguous",
        ),
    ],
)
def test_interrupted_patch_recovery_uses_jobs_get_and_executions_get(
    tmp_path: Path,
    job_kw: dict[str, Any],
    status: str,
    execs: dict[str, dict[str, Any]],
    expected: str,
) -> None:
    """Recover crashed/failed starts using only run.jobs.get + run.executions.get."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    req_iso = (NOW - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seed = {
        "schema": 1,
        "owner": None,
        "dispatched": {
            "dispatch_id": "100-1-prev",
            "status": status,
            "requested_at": req_iso,
            "pre_patch_generation": "1",
            "pre_patch_latest_execution": "",
        },
    }
    gcp = FakeGcp(mod, job=make_base_job(**job_kw), deployer=seed, executions=execs)
    res = mod.execute_dispatch(
        target_raw=json.dumps({**mod.parse_selected_target(sel), "source": "selected"}),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert res.outcome == expected
    assert len(gcp.patches) == (1 if expected == "accepted" else 0)


def test_observed_owner_failure_recovers_before_deadline_without_waiting(
    tmp_path: Path,
) -> None:
    """When jobs.get already reports the owner execution failed, recover at once."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    seed = {
        "schema": 1,
        "owner": "ge-sandbox-base-bake-oom1",
        "attempt": {"attempt_id": "100-1-old", "vm_name": "se-sbx-bake-oom"},
        "dispatched": {
            "dispatch_id": "100-1-old",
            "status": "submitted",
            "requested_at": (NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pre_patch_generation": "1",
            "pre_patch_latest_execution": "",
        },
    }
    job = make_base_job(
        generation="2",
        observed="2",
        latest={
            "name": "ge-sandbox-base-bake-oom1",
            "completionTime": "2026-12-29T21:58:00Z",
            "completionStatus": "EXECUTION_FAILED",
        },
    )
    gcp = FakeGcp(
        mod,
        job=job,
        state={k: v for k, v in seed.items() if k != "dispatched"},
        deployer={"schema": 1, "dispatched": seed["dispatched"]},
        state_gen=2,
        executions={
            "ge-sandbox-base-bake-oom1": {
                "completionTime": "2026-12-29T21:58:00Z",
                "failedCount": 1,
                "taskCount": 1,
            }
        },
    )
    res = mod.execute_dispatch(
        target_raw=json.dumps({**mod.parse_selected_target(sel), "source": "selected"}),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert res.outcome == "accepted"
    assert len(gcp.patches) == 1
    assert gcp.exec_reads == ["ge-sandbox-base-bake-oom1"]
    assert gcp.state is not None
    assert gcp.state["owner"] is None
    assert gcp.state["attempt"]["vm_name"] == "se-sbx-bake-oom"


def test_missing_state_respects_live_or_reconciling_job_and_allows_terminal(
    tmp_path: Path,
) -> None:
    """Missing state.json must block while a Cloud Run execution or update is live."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    tgt = json.dumps({**mod.parse_selected_target(sel), "source": "selected"})

    live_job = make_base_job(latest={"name": "ge-sandbox-base-bake-live9"})
    gcp_live = FakeGcp(
        mod,
        job=live_job,
        state=None,
        executions={"ge-sandbox-base-bake-live9": {"runningCount": 1, "taskCount": 1}},
    )
    p_live = mod.plan_dispatch(
        selected_raw=json.dumps(sel),
        ctx=make_ctx(mod, pub),
        gcp=gcp_live,
        history=FakeHistory(),
        now=NOW,
    )
    assert (p_live.outcome, p_live.exit_code) == ("ambiguous", 1)
    r_live = mod.execute_dispatch(
        target_raw=tgt,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_live,
        history=FakeHistory(),
        now=NOW,
    )
    assert (r_live.outcome, r_live.exit_code) == ("ambiguous", 1)
    assert gcp_live.input_bytes is None and gcp_live.patches == []

    gcp_rec = FakeGcp(mod, job=make_base_job(reconciling=True), state=None)
    assert (
        mod.plan_dispatch(
            selected_raw=json.dumps(sel),
            ctx=make_ctx(mod, pub),
            gcp=gcp_rec,
            history=FakeHistory(),
            now=NOW,
        ).outcome
        == "ambiguous"
    )

    term_job = make_base_job(
        latest={
            "name": "ge-sandbox-base-bake-done1",
            "completionTime": "2026-12-29T21:00:00Z",
            "completionStatus": "EXECUTION_SUCCEEDED",
        }
    )
    gcp_term = FakeGcp(mod, job=term_job, state=None)
    p_term = mod.plan_dispatch(
        selected_raw=json.dumps(sel),
        ctx=make_ctx(mod, pub),
        gcp=gcp_term,
        history=FakeHistory(),
        now=NOW,
    )
    assert p_term.needs_checkout is True and gcp_term.exec_reads == []

    gcp_chk = FakeGcp(
        mod,
        job=live_job,
        state=None,
        executions={
            "ge-sandbox-base-bake-live9": {
                "completionTime": "2026-12-29T21:00:00Z",
                "succeededCount": 1,
                "taskCount": 1,
            }
        },
    )
    p_chk = mod.plan_dispatch(
        selected_raw=json.dumps(sel),
        ctx=make_ctx(mod, pub),
        gcp=gcp_chk,
        history=FakeHistory(),
        now=NOW,
    )
    assert p_chk.needs_checkout is True
    assert gcp_chk.exec_reads == ["ge-sandbox-base-bake-live9"]


@pytest.mark.timeout(5)
def test_gcs_conflict_retries_preserving_staged_input_and_stuck_412_fails_fast(
    tmp_path: Path,
) -> None:
    """A 412 CAS race where an owner appears must never overwrite sandbox-base/input."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    tgt = json.dumps({**mod.parse_selected_target(sel), "source": "selected"})
    existing_payload = b'{"existing":"owner-input"}'
    gcp = FakeGcp(
        mod,
        state={"schema": 1, "owner": None},
        state_gen=1,
        input_bytes=existing_payload,
        input_gen=500,
    )
    gcp.conflict_once = {
        "schema": 1,
        "dispatched": {
            "dispatch_id": "100-1-racer",
            "status": "submitted",
            "requested_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    res = mod.execute_dispatch(
        target_raw=tgt,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert res.outcome == "queued" and gcp.patches == []
    assert gcp.input_bytes == existing_payload
    assert gcp.input_gen == 500
    assert "upload_input" not in gcp.events
    assert gcp.state is not None
    assert gcp.state["owner"] == "ge-sandbox-base-bake-racer"
    assert gcp.deployer["dispatched"]["dispatch_id"] == "100-1-racer"

    stuck = FakeGcp(mod, state={"schema": 1, "owner": None}, state_gen=1)
    stuck.always_conflict_same_gen = True
    with pytest.raises(mod.DispatchError, match="unchanged generation"):
        mod.execute_dispatch(
            target_raw=tgt,
            hosted_root=hosted,
            ctx=make_ctx(mod, pub),
            gcp=stuck,
            history=FakeHistory(),
            now=NOW,
        )


def test_patch_failure_records_status_and_redacts_secrets(tmp_path: Path) -> None:
    """Deterministic 4xx marks failed; ambiguous 5xx stays submitting; tokens clean."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    tgt = json.dumps({**mod.parse_selected_target(sel), "source": "selected"})

    g400 = FakeGcp(
        mod, patch_error=mod.HttpStatusError(400, "bad Bearer ya29.secret_tok")
    )
    r400 = mod.execute_dispatch(
        target_raw=tgt,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=g400,
        history=FakeHistory(),
        now=NOW,
    )
    assert (r400.outcome, r400.exit_code) == ("failed", 1)
    assert "ya29.secret_tok" not in r400.reason
    assert g400.state is not None
    assert g400.deployer["dispatched"]["status"] == "failed"

    g503 = FakeGcp(mod, patch_error=mod.HttpStatusError(503, "timeout"))
    r503 = mod.execute_dispatch(
        target_raw=tgt,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=g503,
        history=FakeHistory(),
        now=NOW,
    )
    assert (r503.outcome, r503.exit_code) == ("failed", 1)
    assert g503.state is not None
    assert g503.deployer["dispatched"]["status"] == "submitting"


def test_skipped_or_ambiguous_dispatch_never_overwrites_staged_input(
    tmp_path: Path,
) -> None:
    """Superseded, rollback-held, and ambiguous runs must not overwrite input."""
    mod = load_dispatcher()
    pub, sha1 = make_public(tmp_path)
    sha2 = commit_files(pub, {"README.md": "newer\n"}, "p2")
    hosted, priv, tree = make_hosted(tmp_path)
    s_old = make_selected(
        public_sha=sha1,
        private_sha=priv,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree,
    )
    s_new = make_selected(
        public_sha=sha2,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    tgt_old = json.dumps({**mod.parse_selected_target(s_old), "source": "selected"})

    gcp_sup = FakeGcp(mod)
    r_sup = mod.execute_dispatch(
        target_raw=tgt_old,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_sup,
        history=FakeHistory(success=(sha2, s_new), newest=(sha2, s_new)),
        now=NOW,
    )
    assert r_sup.outcome == "skipped"
    assert gcp_sup.input_bytes is None
    assert "upload_input" not in gcp_sup.events

    rb_seed = {
        "schema": 1,
        "owner": None,
        "rollback": {
            "recorded_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "watermark": {"public_sha": sha1, "run_number": 10, "release_id": "100-1"},
        },
    }
    gcp_rb = FakeGcp(mod, deployer=rb_seed)
    r_rb = mod.execute_dispatch(
        target_raw=tgt_old,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_rb,
        history=FakeHistory(),
        now=NOW,
    )
    assert r_rb.outcome == "skipped" and "rollback-held" in r_rb.reason
    assert gcp_rb.input_bytes is None


def test_fully_qualified_latest_execution_name_recovers_owner_before_deadline(
    tmp_path: Path,
) -> None:
    """Fully qualified latestCreatedExecution.name matches short owner name."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    seed = {
        "schema": 1,
        "owner": "ge-sandbox-base-bake-oom2",
        "dispatched": {
            "dispatch_id": "100-1-old",
            "status": "submitted",
            "requested_at": (NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pre_patch_generation": "1",
            "pre_patch_latest_execution": "",
        },
    }
    full_exec = (
        "projects/proj/locations/us-east1/jobs/ge-sandbox-base-bake"
        "/executions/ge-sandbox-base-bake-oom2"
    )
    job = make_base_job(
        generation="2",
        observed="2",
        latest={
            "name": full_exec,
            "completionTime": "2026-12-29T21:58:00Z",
            "completionStatus": "EXECUTION_FAILED",
        },
    )
    gcp = FakeGcp(
        mod,
        job=job,
        state={k: v for k, v in seed.items() if k != "dispatched"},
        deployer={"schema": 1, "dispatched": seed["dispatched"]},
        state_gen=2,
        executions={
            "ge-sandbox-base-bake-oom2": {
                "completionTime": "2026-12-29T21:58:00Z",
                "failedCount": 1,
                "taskCount": 1,
            }
        },
    )
    res = mod.execute_dispatch(
        target_raw=json.dumps({**mod.parse_selected_target(sel), "source": "selected"}),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(),
        now=NOW,
    )
    assert res.outcome == "accepted" and len(gcp.patches) == 1
    assert gcp.exec_reads == ["ge-sandbox-base-bake-oom2"]


def test_non_default_job_timeout_controls_owner_recovery_deadline(
    tmp_path: Path,
) -> None:
    """Configured Cloud Run timeout governs when executions.get may be called."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    tgt = json.dumps({**mod.parse_selected_target(sel), "source": "selected"})
    job_30m = make_base_job(timeout="1800s")

    # 20 min elapsed (< 30 min configured timeout) -> busy, zero execution GETs.
    active_within: dict[str, Any] = {
        "dispatch_id": "100-1-t30",
        "status": "submitted",
        "requested_at": (NOW - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pre_patch_generation": "1",
        "pre_patch_latest_execution": "",
    }
    seed_within: dict[str, Any] = {
        "schema": 1,
        "owner": "ge-sandbox-base-bake-t30",
        "dispatched": active_within,
    }
    gcp_within = FakeGcp(
        mod,
        job=job_30m,
        state={"schema": 1, "owner": seed_within["owner"]},
        deployer={"schema": 1, "dispatched": active_within},
        state_gen=2,
    )
    r_within = mod.execute_dispatch(
        target_raw=tgt,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_within,
        history=FakeHistory(),
        now=NOW,
    )
    assert r_within.outcome == "queued" and gcp_within.exec_reads == []

    # 35 min elapsed (> 30 min configured, < 120 min default) -> recovers via GET.
    seed_past: dict[str, Any] = {
        **seed_within,
        "dispatched": {
            **active_within,
            "requested_at": (NOW - timedelta(minutes=35)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        },
    }
    gcp_past = FakeGcp(
        mod,
        job=job_30m,
        state={"schema": 1, "owner": seed_past["owner"]},
        deployer={"schema": 1, "dispatched": seed_past["dispatched"]},
        state_gen=2,
        executions={
            "ge-sandbox-base-bake-t30": {
                "completionTime": "2026-12-29T21:55:00Z",
                "failedCount": 1,
                "taskCount": 1,
            }
        },
    )
    r_past = mod.execute_dispatch(
        target_raw=tgt,
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_past,
        history=FakeHistory(),
        now=NOW,
    )
    assert r_past.outcome == "accepted"
    assert gcp_past.exec_reads == ["ge-sandbox-base-bake-t30"]
