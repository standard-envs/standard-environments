"""End-to-end plan, dispatch, ordering, cache, and rollback tests for sandbox-base."""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_bake_test_support import (
    CA_V1,
    CA_V2,
    CP_A,
    NOW,
    SHELL_A,
    SHELL_B,
    FakeGcp,
    FakeHistory,
    commit_files,
    init_repo,
    load_dispatcher,
    make_base_job,
    make_ctx,
    make_hosted,
    make_public,
    make_selected,
    run_git,
)


def test_unchanged_cached_tick_skips_checkout_and_input_changes_dispatch(
    tmp_path: Path,
) -> None:
    """Identical tick skips checkout; shell, CA, or baker_version bump dispatches."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path, SHELL_A)
    hosted, priv_sha, tree = make_hosted(tmp_path, baker_version=1)
    sel = make_selected(public_sha=pub_sha, private_sha=priv_sha, recipe_tree=tree)
    confirmed = {
        "dispatch_id": "100-1-old",
        "release_id": "100-1",
        "run_number": 10,
        "public_sha": pub_sha,
        "private_sha": priv_sha,
        "private_repository": "standard-envs/standard-environments-cloud",
        "control_plane": CP_A,
        "recipe_tree": tree,
        "shell_digest": SHELL_A,
        "ca_key_version": CA_V1,
        "baker_version": 1,
        "image": "sandbox-base-auto-1",
        "fingerprint": "fp1",
    }
    seed = {
        "schema": 1,
        "dispatched": {**confirmed, "status": "submitted"},
        "last_confirmed": confirmed,
        "last_accepted": {
            "public_sha": pub_sha,
            "run_number": 10,
            "release_id": "100-1",
        },
    }
    hist = FakeHistory(success=(pub_sha, sel), newest=(pub_sha, sel))

    gcp = FakeGcp(mod, deployer=seed)
    p1 = mod.plan_dispatch(
        selected_raw=json.dumps(sel),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert (p1.outcome, p1.needs_checkout) == ("skipped", False)

    gcp_ca = FakeGcp(mod, job=make_base_job(ca_key=CA_V2), deployer=seed)
    assert (
        mod.plan_dispatch(
            selected_raw=json.dumps(sel),
            ctx=make_ctx(mod, pub),
            gcp=gcp_ca,
            history=hist,
            now=NOW,
        ).needs_checkout
        is True
    )

    pub_sha2 = commit_files(pub, {"sandbox_image/shell.digest": f"{SHELL_B}\n"}, "p2")
    sel2 = make_selected(
        public_sha=pub_sha2,
        private_sha=priv_sha,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree,
    )
    hist2 = FakeHistory(success=(pub_sha2, sel2), newest=(pub_sha2, sel2))
    assert (
        mod.plan_dispatch(
            selected_raw=json.dumps(sel2),
            ctx=make_ctx(mod, pub),
            gcp=gcp,
            history=hist2,
            now=NOW,
        ).needs_checkout
        is True
    )

    priv_sha2 = commit_files(hosted, {"web_note.txt": "ui only\n"}, "ui")
    sel_ui = make_selected(
        public_sha=pub_sha,
        private_sha=priv_sha2,
        release_id="102-1",
        run_number=12,
        recipe_tree=tree,
    )
    hist_ui = FakeHistory(success=(pub_sha, sel_ui), newest=(pub_sha, sel_ui))
    p_ui = mod.plan_dispatch(
        selected_raw=json.dumps(sel_ui),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist_ui,
        now=NOW,
    )
    assert p_ui.needs_checkout is True
    r_ui = mod.execute_dispatch(
        target_raw=json.dumps(p_ui.target),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist_ui,
        now=NOW,
    )
    assert r_ui.outcome == "skipped" and gcp.patches == []
    p_cached = mod.plan_dispatch(
        selected_raw=json.dumps(sel_ui),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist_ui,
        now=NOW,
    )
    assert (p_cached.outcome, p_cached.needs_checkout) == ("skipped", False)

    priv_sha3 = commit_files(
        hosted,
        {"scripts/sandbox_bake_inputs.py": "BAKE_FINGERPRINT_VERSION = 2\n"},
        "v2",
    )
    sel_v2 = make_selected(
        public_sha=pub_sha,
        private_sha=priv_sha3,
        release_id="103-1",
        run_number=13,
        recipe_tree=tree,
    )
    tgt_v2 = {**mod.parse_selected_target(sel_v2), "source": "selected"}
    r_v2 = mod.execute_dispatch(
        target_raw=json.dumps(tgt_v2),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=FakeHistory(success=(pub_sha, sel_v2), newest=(pub_sha, sel_v2)),
        now=NOW,
    )
    assert r_v2.outcome == "accepted" and len(gcp.patches) == 1
    assert gcp.state is not None and gcp.state["desired"]["baker_version"] == 2


def test_stale_fallback_preserves_and_reconsiders_queued_recipe_target(
    tmp_path: Path,
) -> None:
    """Older app fallback never overwrites a pending newer recipe-only target."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv1, tree1 = make_hosted(tmp_path)
    priv2 = commit_files(hosted, {"sandbox_image/install.sh": "v2\n"}, "r2")
    tree2 = run_git(hosted, "rev-parse", f"{priv2}:sandbox_image")

    older_app = make_selected(
        public_sha=pub_sha,
        private_sha=priv1,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree1,
    )
    seed = {
        "schema": 1,
        "queued": {
            "dispatch_id": "101-1-q",
            "release_id": "101-1",
            "run_number": 11,
            "public_sha": pub_sha,
            "private_sha": priv2,
            "private_repository": "standard-envs/standard-environments-cloud",
            "control_plane": CP_A,
            "recipe_tree": tree2,
            "shell_digest": SHELL_A,
            "ca_key_version": CA_V1,
            "baker_version": 1,
            "input_generation": 10,
            "input_sha256": "0" * 64,
        },
        "last_accepted": {
            "public_sha": pub_sha,
            "run_number": 11,
            "release_id": "101-1",
        },
    }
    newer_build = make_selected(
        public_sha=pub_sha,
        private_sha=priv2,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree2,
    )
    forged = {
        "schema": 1,
        "last_confirmed": seed["queued"],
        "verified_private": seed["queued"],
        "last_accepted": {
            "public_sha": pub_sha,
            "run_number": 999,
            "release_id": "999-1",
        },
        "rollback": {"watermark": seed["last_accepted"]},
        "desired": seed["queued"],
        "active_dispatch": {"dispatch_id": "101-1-q"},
        "result": {
            "dispatch_id": "101-1-q",
            "action": "promoted",
            "execution": "bogus",
        },
    }
    gcp = FakeGcp(mod, deployer=seed, state=forged, state_gen=2)
    hist = FakeHistory(
        success=(pub_sha, older_app),
        newest=(pub_sha, older_app),
        verified_builds={"101-1": newer_build},
    )
    plan = mod.plan_dispatch(
        selected_raw=json.dumps(older_app),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert plan.needs_checkout is True and plan.target is not None
    assert (plan.target["private_sha"], plan.target["source"]) == (
        priv2,
        "saved_queued",
    )
    res = mod.execute_dispatch(
        target_raw=json.dumps(plan.target),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert res.outcome == "accepted"
    assert gcp.state is not None and gcp.state["desired"]["private_sha"] == priv2
    assert gcp.deployer["queued"] is None
    assert gcp.deployer["dispatched"]["private_sha"] == priv2
    assert not gcp.deployer.get("last_confirmed")
    assert gcp.patches[0]["template"]["template"]["containers"][0]["image"] == CP_A


def test_public_only_unconfigured_pre_controller_and_missing_tree(
    tmp_path: Path,
) -> None:
    """Missing pair/job/controller skip; missing tree recovers; mismatch fails."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    pre = init_repo(tmp_path / "pre")
    pre_sha = commit_files(pre, {"sandbox_image/install.sh": "old\n"}, "pre")
    sel_pre = make_selected(public_sha=pub_sha, private_sha=pre_sha)

    assert (
        mod.plan_dispatch(
            selected_raw="",
            ctx=make_ctx(mod, pub),
            gcp=FakeGcp(mod),
            history=FakeHistory(),
            now=NOW,
        ).outcome
        == "skipped"
    )
    assert (
        mod.plan_dispatch(
            selected_raw=json.dumps(sel_pre),
            ctx=make_ctx(mod, pub),
            gcp=FakeGcp(mod, metadata={}),
            history=FakeHistory(),
            now=NOW,
        ).outcome
        == "skipped"
    )
    res_pre = mod.execute_dispatch(
        target_raw=json.dumps(
            {**mod.parse_selected_target(sel_pre), "source": "selected"}
        ),
        hosted_root=pre,
        ctx=make_ctx(mod, pub),
        gcp=FakeGcp(mod),
        history=FakeHistory(),
        now=NOW,
    )
    assert res_pre.outcome == "skipped" and "pre-controller" in res_pre.reason

    h2, priv2, tree2 = make_hosted(tmp_path / "h2")
    sel_nt = make_selected(public_sha=pub_sha, private_sha=priv2, recipe_tree=None)
    gcp2 = FakeGcp(mod)
    res_ok = mod.execute_dispatch(
        target_raw=json.dumps(
            {**mod.parse_selected_target(sel_nt), "source": "selected"}
        ),
        hosted_root=h2,
        ctx=make_ctx(mod, pub),
        gcp=gcp2,
        history=FakeHistory(),
        now=NOW,
    )
    assert res_ok.outcome == "accepted"
    assert gcp2.state is not None and gcp2.state["desired"]["recipe_tree"] == tree2
    with pytest.raises(mod.DispatchError, match="sandbox_recipe_tree mismatch"):
        mod.prepare_hosted_input(h2, priv2, pub_sha, expected_tree="0" * 40)


def test_superseded_by_newer_commit_or_attempt_is_skipped(tmp_path: Path) -> None:
    """Older commit or older build run_number/attempt skips."""
    mod = load_dispatcher()
    pub, sha1 = make_public(tmp_path)
    sha2 = commit_files(pub, {"README.md": "newer\n"}, "p2")
    _, priv, tree = make_hosted(tmp_path)
    s_old = make_selected(
        public_sha=sha1,
        private_sha=priv,
        release_id="90-1",
        run_number=9,
        recipe_tree=tree,
    )
    s_new = make_selected(
        public_sha=sha2,
        private_sha=priv,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree,
    )
    r1 = mod.plan_dispatch(
        selected_raw=json.dumps(s_old),
        ctx=make_ctx(mod, pub),
        gcp=FakeGcp(mod),
        history=FakeHistory(success=(sha2, s_new), newest=(sha2, s_new)),
        now=NOW,
    )
    assert r1.outcome == "skipped" and "superseded" in r1.reason

    s_att2 = make_selected(
        public_sha=sha2,
        private_sha=priv,
        release_id="100-2",
        run_number=10,
        recipe_tree=tree,
    )
    r2 = mod.plan_dispatch(
        selected_raw=json.dumps(s_new),
        ctx=make_ctx(mod, pub),
        gcp=FakeGcp(mod),
        history=FakeHistory(success=(sha1, s_old), newest=(sha2, s_att2)),
        now=NOW,
    )
    assert r2.outcome == "skipped" and "superseded" in r2.reason


def test_cached_newer_pair_advances_last_accepted_to_block_delayed_older_recipe(
    tmp_path: Path,
) -> None:
    """A cached skip on a newer pair updates last_accepted against delayed runs."""
    mod = load_dispatcher()
    pub, sha1 = make_public(tmp_path)
    sha2 = commit_files(pub, {"README.md": "c2\n"}, "p2")
    hosted, priv1, tree1 = make_hosted(tmp_path)
    priv2 = commit_files(hosted, {"sandbox_image/install.sh": "v2\n"}, "r2")
    tree2 = run_git(hosted, "rev-parse", f"{priv2}:sandbox_image")

    confirmed = {
        "dispatch_id": "100-1-ok",
        "release_id": "100-1",
        "run_number": 10,
        "public_sha": sha1,
        "private_sha": priv1,
        "private_repository": "standard-envs/standard-environments-cloud",
        "control_plane": CP_A,
        "recipe_tree": tree1,
        "shell_digest": SHELL_A,
        "ca_key_version": CA_V1,
        "baker_version": 1,
    }
    seed = {
        "schema": 1,
        "last_confirmed": confirmed,
        "last_accepted": {"public_sha": sha1, "run_number": 10, "release_id": "100-1"},
    }
    gcp = FakeGcp(mod, deployer=seed)
    s_old_main = make_selected(
        public_sha=sha1,
        private_sha=priv1,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree1,
    )
    hist = FakeHistory(success=(sha1, s_old_main), newest=(sha1, s_old_main))
    s_newer_cached = make_selected(
        public_sha=sha2,
        private_sha=priv1,
        release_id="120-1",
        run_number=12,
        recipe_tree=tree1,
    )
    p_skip = mod.plan_dispatch(
        selected_raw=json.dumps(s_newer_cached),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert (p_skip.outcome, p_skip.needs_checkout) == ("skipped", False)
    assert gcp.deployer["last_accepted"] == {
        "public_sha": sha2,
        "run_number": 12,
        "release_id": "120-1",
    }
    # Identical tick performs no additional GCS state write.
    writes_before = [e for e in gcp.events if e.startswith("write_")]
    mod.plan_dispatch(
        selected_raw=json.dumps(s_newer_cached),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert [e for e in gcp.events if e.startswith("write_")] == writes_before

    # Delayed earlier build on sha2 with different recipe is now rejected.
    s_delayed = make_selected(
        public_sha=sha2,
        private_sha=priv2,
        release_id="110-1",
        run_number=11,
        recipe_tree=tree2,
    )
    p_delayed = mod.plan_dispatch(
        selected_raw=json.dumps(s_delayed),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert p_delayed.outcome == "skipped" and "superseded" in p_delayed.reason


def test_forged_desired_in_baker_writable_state_is_rejected_for_verified_release(
    tmp_path: Path,
) -> None:
    """Forged state['desired'] cannot trick Deploy into PATCHing an attacker digest."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv1, tree1 = make_hosted(tmp_path)
    priv2 = commit_files(hosted, {"sandbox_image/install.sh": "v2\n"}, "r2")
    tree2 = run_git(hosted, "rev-parse", f"{priv2}:sandbox_image")
    evil_cp = (
        "us-east1-docker.pkg.dev/attacker-proj/evil/control-plane@sha256:" + "e" * 64
    )
    legit_cand = make_selected(
        public_sha=pub_sha,
        private_sha=priv1,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree1,
    )
    legit_newer = make_selected(
        public_sha=pub_sha,
        private_sha=priv2,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree2,
    )

    # The release exists, but its recorded image differs from the journal.
    forged_desired: dict[str, object] = {
        "dispatch_id": "101-1-evil",
        "release_id": "101-1",
        "run_number": 11,
        "public_sha": pub_sha,
        "private_sha": priv2,
        "private_repository": "standard-envs/standard-environments-cloud",
        "control_plane": evil_cp,
        "recipe_tree": tree2,
        "shell_digest": SHELL_A,
        "ca_key_version": CA_V1,
        "baker_version": 1,
    }
    forged_digest_state = {"schema": 1, "owner": None, "desired": forged_desired}
    hist_real = FakeHistory(
        success=(pub_sha, legit_cand),
        newest=(pub_sha, legit_cand),
        verified_builds={"101-1": legit_newer},
    )
    p1 = mod.plan_dispatch(
        selected_raw=json.dumps(legit_cand),
        ctx=make_ctx(mod, pub),
        gcp=FakeGcp(mod, state=forged_digest_state, state_gen=3),
        history=hist_real,
        now=NOW,
    )
    assert p1.needs_checkout is True and p1.target is not None
    assert p1.target["source"] == "selected"
    assert p1.target["control_plane"] == CP_A
    assert p1.target["release_id"] == "100-1"

    # A larger run number in the journal carries no authority either.
    forged_id_state = {
        "schema": 1,
        "queued": {
            **forged_desired,
            "release_id": "999999-1",
            "run_number": 99999,
        },
    }
    p2 = mod.plan_dispatch(
        selected_raw=json.dumps(legit_cand),
        ctx=make_ctx(mod, pub),
        gcp=FakeGcp(mod, state=forged_id_state, state_gen=3),
        history=hist_real,
        now=NOW,
    )
    assert p2.needs_checkout is True and p2.target is not None
    assert p2.target["source"] == "selected"
    assert p2.target["control_plane"] == CP_A

    # The dispatch step rechecks the saved pair independently of planning.
    gcp_exec = FakeGcp(mod, state=forged_digest_state, state_gen=3)
    tampered_tgt = {
        "release_id": "101-1",
        "run_number": 11,
        "public_sha": pub_sha,
        "private_sha": priv2,
        "private_repository": "standard-envs/standard-environments-cloud",
        "control_plane": evil_cp,
        "recipe_tree": tree2,
        "source": "saved_queued",
    }
    r3 = mod.execute_dispatch(
        target_raw=json.dumps(tampered_tgt),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_exec,
        history=hist_real,
        now=NOW,
    )
    assert (r3.outcome, r3.exit_code) == ("failed", 1)
    assert gcp_exec.patches == [] and gcp_exec.input_bytes is None


def test_terminal_owner_with_confirmed_inputs_skips_instead_of_rebaking(
    tmp_path: Path,
) -> None:
    """A terminal owner with matching last_confirmed skips in both plan and dispatch."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv1, tree1 = make_hosted(tmp_path)
    priv2 = commit_files(hosted, {"README.md": "docs only\n"}, "r2")
    s1 = make_selected(
        public_sha=pub_sha,
        private_sha=priv1,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree1,
    )
    s2 = make_selected(
        public_sha=pub_sha,
        private_sha=priv2,
        release_id="101-1",
        run_number=11,
        recipe_tree=tree1,
    )
    confirmed = {
        "dispatch_id": "100-1-ok",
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
    }
    term_exec = {"ge-sandbox-base-bake-old": {"completionTime": "2026-12-29T21:00:00Z"}}
    seed_state = {
        "schema": 1,
        "last_confirmed": confirmed,
        "last_accepted": {
            "public_sha": pub_sha,
            "run_number": 10,
            "release_id": "100-1",
        },
    }
    hist1 = FakeHistory(success=(pub_sha, s1), newest=(pub_sha, s1))
    gcp_plan = FakeGcp(
        mod,
        deployer=seed_state,
        state={"schema": 1, "owner": "ge-sandbox-base-bake-old"},
        state_gen=4,
        executions=term_exec,
    )
    p = mod.plan_dispatch(
        selected_raw=json.dumps(s1),
        ctx=make_ctx(mod, pub),
        gcp=gcp_plan,
        history=hist1,
        now=NOW,
    )
    assert p.outcome == "skipped" and p.needs_checkout is False
    assert gcp_plan.state is not None and gcp_plan.state["owner"] is None

    # Uncached new private_sha with same recipe_tree checks out, then dispatch skips.
    hist2 = FakeHistory(success=(pub_sha, s2), newest=(pub_sha, s2))
    gcp_disp = FakeGcp(
        mod,
        deployer=seed_state,
        state={"schema": 1, "owner": "ge-sandbox-base-bake-old"},
        state_gen=4,
        executions=term_exec,
    )
    p2 = mod.plan_dispatch(
        selected_raw=json.dumps(s2),
        ctx=make_ctx(mod, pub),
        gcp=gcp_disp,
        history=hist2,
        now=NOW,
    )
    assert p2.needs_checkout is True and p2.target is not None
    d2 = mod.execute_dispatch(
        target_raw=json.dumps(p2.target),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp_disp,
        history=hist2,
        now=NOW,
    )
    assert d2.outcome == "skipped" and d2.exit_code == 0
    assert gcp_disp.patches == [] and gcp_disp.input_bytes is None
    assert gcp_disp.state is not None
    assert gcp_disp.state["owner"] is None
    assert gcp_disp.deployer["verified_private"]["private_sha"] == priv2
    assert gcp_disp.deployer["last_accepted"]["release_id"] == "101-1"


def test_journal_confirmation_cannot_suppress_real_dispatch(tmp_path: Path) -> None:
    """A controller confirmation cannot stand in for a deployer record."""
    mod = load_dispatcher()
    pub, sha = make_public(tmp_path)
    hosted, private, tree = make_hosted(tmp_path)
    selection = make_selected(public_sha=sha, private_sha=private, recipe_tree=tree)
    forged = {
        "dispatch_id": "100-1-not-run",
        "public_sha": sha,
        "private_sha": private,
        "recipe_tree": tree,
        "ca_key_version": CA_V1,
        "shell_digest": SHELL_A,
        "baker_version": 1,
    }
    journal = {
        "schema": 1,
        "desired": forged,
        "last_confirmed": forged,
        "verified_private": forged,
        "result": {
            "dispatch_id": "100-1-not-run",
            "action": "promoted",
            "execution": "bogus",
        },
    }
    gcp = FakeGcp(mod, state=journal, state_gen=3)
    ctx = make_ctx(mod, pub)
    hist = FakeHistory(success=(sha, selection))
    plan = mod.plan_dispatch(
        selected_raw=json.dumps(selection), ctx=ctx, gcp=gcp, history=hist, now=NOW
    )
    assert plan.outcome == "checkout"
    result = mod.execute_dispatch(
        target_raw=json.dumps(plan.target),
        hosted_root=hosted,
        ctx=ctx,
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert result.outcome == "accepted"
    assert gcp.patches[0]["template"]["template"]["containers"][0]["image"] == CP_A
    assert gcp.exec_reads == []


@pytest.mark.parametrize(
    "case",
    [
        "promoted",
        "noop",
        "resolved-noop",
        "other-platform",
        "different-repository",
        "different-index",
        "registry-missing",
        "ambiguous-platform",
        "condition",
        "baked",
        "failed",
        "wrong-id",
        "wrong-execution",
        "args",
        "image",
        "incomplete",
        "no-success",
        "failedCount",
        "cancelledCount",
    ],
)
def test_confirmation_requires_result_and_matching_successful_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Match Cloud Run evidence to the deployer's own dispatch."""
    mod = load_dispatcher()
    pub, sha = make_public(tmp_path)
    _, private, tree = make_hosted(tmp_path)
    selection = make_selected(public_sha=sha, private_sha=private, recipe_tree=tree)
    did, name = "100-1-original", "ge-sandbox-base-bake-task"
    repository = CP_A.split("@")[0]
    amd64, arm64 = ("sha256:" + char * 64 for char in "bc")
    index_type = "application/vnd.oci.image.index.v1+json"
    image_type = "application/vnd.oci.image.manifest.v1+json"
    platforms = [("amd64", amd64), ("arm64", arm64), ("unknown", "sha256:" + "d" * 64)]
    if case == "ambiguous-platform":
        platforms.append(("amd64", "sha256:" + "e" * 64))
    index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": index_type,
            "manifests": [
                {
                    "mediaType": image_type,
                    "digest": digest,
                    "size": 1234,
                    "platform": {
                        "os": "unknown" if arch == "unknown" else "linux",
                        "architecture": arch,
                    },
                }
                for arch, digest in platforms
            ],
        }
    ).encode()
    parent = "sha256:" + hashlib.sha256(index).hexdigest()
    if case == "different-index":
        parent = "sha256:" + "f" * 64
    pinned = f"{repository}@{parent}"
    resolved = {
        "resolved-noop": f"{repository}@{amd64}",
        "other-platform": f"{repository}@{arm64}",
        "different-repository": f"{repository.replace('/ge/', '/other/')}@{amd64}",
        "different-index": f"{repository}@{amd64}",
        "registry-missing": f"{repository}@{amd64}",
        "ambiguous-platform": f"{repository}@{amd64}",
        "image": CP_A,
    }

    @contextmanager
    def read_index(
        request: urllib.request.Request, *, timeout: int
    ) -> Iterator[SimpleNamespace]:
        """Serve the index at its by-digest registry endpoint."""
        host, path = repository.split("/", 1)
        assert request.full_url == f"https://{host}/v2/{path}/manifests/{parent}"
        assert index_type in (request.get_header("Accept") or "")
        if case == "registry-missing":
            raise urllib.error.HTTPError(
                request.full_url, 404, "Not Found", Message(), None
            )
        yield SimpleNamespace(headers={}, read=lambda: index)

    monkeypatch.setattr(urllib.request, "urlopen", read_index)
    sent = {
        "dispatch_id": did,
        "status": "submitted",
        "public_sha": sha,
        "private_sha": private,
        "recipe_tree": tree,
        "private_repository": "standard-envs/standard-environments-cloud",
        "run_number": 10,
        "release_id": "100-1",
        "control_plane": pinned if case in resolved else CP_A,
        "ca_key_version": CA_V1,
        "shell_digest": SHELL_A,
        "baker_version": 1,
        "input_generation": 2,
        "input_sha256": "a" * 64,
    }
    result = {
        "dispatch_id": "other" if case == "wrong-id" else did,
        "execution": "other" if case == "wrong-execution" else name,
        "action": case if case in ("noop", "baked", "failed") else "promoted",
    }
    if case == "resolved-noop":
        result["action"] = "noop"
    journal = {
        "schema": 1,
        "result": result,
        "last_confirmed": {**sent, "baker_version": 42},
    }
    container = {"image": resolved.get(case, CP_A), "args": [did]}
    if case == "args":
        container["args"] = ["other"]
    execution: dict[str, Any] = {
        "template": {"containers": [container]},
        "completionTime": "" if case == "incomplete" else "2026-12-29T21:00:00Z",
        "succeededCount": 0 if case in ("condition", "no-success") else 1,
        "failedCount": int(case == "failedCount"),
        "cancelledCount": int(case == "cancelledCount"),
    }
    if case == "condition":
        execution["conditions"] = [
            {"type": "Completed", "state": "CONDITION_SUCCEEDED"}
        ]
    job = make_base_job(
        latest={"name": name, "completionStatus": "EXECUTION_SUCCEEDED"}
    )
    gcp = FakeGcp(
        mod,
        job=job,
        state=journal,
        state_gen=5,
        deployer={"schema": 1, "dispatched": sent},
        executions={name: execution},
    )
    if case in resolved:
        transport = mod.GcpHttp("test-token")

        def matches(pinned_image: str, execution_image: str) -> bool:
            """Use the production registry check for the reported execution image."""
            return bool(
                transport.matches_execution_image(pinned_image, execution_image)
            )

        monkeypatch.setattr(gcp, "matches_execution_image", matches, raising=False)
    args = dict(ctx=make_ctx(mod, pub), gcp=gcp, history=FakeHistory(), now=NOW)
    plan = mod.plan_dispatch(selected_raw=json.dumps(selection), **args)
    if case in ("promoted", "noop", "condition", "resolved-noop"):
        assert plan.outcome == "skipped"
        assert gcp.deployer["last_confirmed"] == sent
        assert gcp.exec_reads == [name]
        before = gcp.deployer_gen, gcp.state_gen
        assert (
            mod.plan_dispatch(selected_raw=json.dumps(selection), **args).outcome
            == "skipped"
        )
        assert (gcp.deployer_gen, gcp.state_gen) == before
        assert gcp.exec_reads == [name]
    else:
        assert not gcp.deployer.get("last_confirmed")
        assert plan.outcome != "skipped"
