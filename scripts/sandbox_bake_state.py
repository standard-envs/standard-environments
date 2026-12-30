"""Release ordering, Cloud Run execution recovery and generation-matched writes."""

from __future__ import annotations

import copy
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from scripts import deploy_decide
from scripts.sandbox_bake_transport import (
    CONTROL_PLANE_REF_RE,
    DEFAULT_TIMEOUT_SECONDS,
    DURATION_RE,
    RELEASE_ID_RE,
    SCHEMA_VERSION,
    SHA40_RE,
    TARGET_KEYS,
    DispatchContext,
    DispatchError,
    PreconditionFailedError,
    Record,
)


def parse_selected_target(selected: Record | None) -> Record | None:
    """Validate and normalize a paired Migrate selection payload, or None."""
    if not isinstance(selected, dict) or not isinstance(selected.get("pair"), dict):
        return None
    pair = selected["pair"]
    priv = pair.get("private") or {}
    pub_sha = str(selected.get("commit") or "")
    priv_sha = str(priv.get("sha") or "")
    priv_repo = str(priv.get("repository") or "")
    rel_id = str(pair.get("release_id") or "")
    run_no = selected.get("run_number")
    cp = str(selected.get("control_plane") or "")
    tree = selected.get("sandbox_recipe_tree")
    tree_ok = tree is None or (isinstance(tree, str) and bool(SHA40_RE.fullmatch(tree)))
    if not (
        SHA40_RE.fullmatch(pub_sha)
        and (pair.get("public") or {}).get("sha") == pub_sha
        and SHA40_RE.fullmatch(priv_sha)
        and priv_repo
        and RELEASE_ID_RE.fullmatch(rel_id)
        and type(run_no) is int
        and run_no >= 1
        and CONTROL_PLANE_REF_RE.fullmatch(cp)
        and tree_ok
    ):
        raise DispatchError("invalid paired release selection")
    return {
        "release_id": rel_id,
        "run_number": run_no,
        "public_sha": pub_sha,
        "private_sha": priv_sha,
        "private_repository": priv_repo,
        "control_plane": cp,
        "recipe_tree": tree or "",
    }


def _order_record(rec: Record | None) -> Record | None:
    """Keep just the release fields used to order two targets."""
    if not rec or not (sha := rec.get("commit") or rec.get("public_sha")):
        return None
    release = (rec.get("pair") or rec).get("release_id")
    if release and "run_number" in rec:
        return dict(public_sha=sha, release_id=release, run_number=rec["run_number"])
    return {"public_sha": sha}


def _order_payload(rec: Record) -> Record:
    """Adapt a deployer record to the existing app release comparison."""
    if "commit" in rec:
        return rec
    payload = {"commit": rec["public_sha"]}
    if "release_id" in rec:
        payload.update(
            run_number=rec["run_number"], pair={"release_id": rec["release_id"]}
        )
    return payload


def is_older_target(cand: Record, ref: Record | None, *, repo_root: Path) -> bool:
    """Reuse deploy_decide.superseded and older_build for strict ordering."""
    if not ref:
        return False
    c, r = _order_payload(cand), _order_payload(ref)
    if c["commit"] != r["commit"]:
        return deploy_decide.superseded(c["commit"], r["commit"], cwd=repo_root)
    return deploy_decide.older_build(c, r)


def newest_order(records: list[Record | None], *, repo_root: Path) -> Record | None:
    """Select the newest ordering record among non-empty candidates."""
    best: Record | None = None
    for item in records:
        rec = _order_record(item)
        if rec and (best is None or is_older_target(best, rec, repo_root=repo_root)):
            best = rec
    return best


def _execution_terminal(ex: Record) -> bool:
    """Return True only when a Cloud Run v2 Execution is confirmed finished."""
    done_states = ("CONDITION_SUCCEEDED", "CONDITION_FAILED")
    if ex.get("completionTime") or any(
        c.get("type") == "Completed" and c.get("state") in done_states
        for c in (ex.get("conditions") or [])
    ):
        return True
    if ex.get("reconciling"):
        return False
    done = sum(
        int(ex.get(k) or 0) for k in ("succeededCount", "failedCount", "cancelledCount")
    )
    return int(ex.get("runningCount") or 0) == 0 and done >= int(
        ex.get("taskCount") or 1
    )


def _first_args(obj: Record) -> list[str]:
    """Extract containers[0].args from a Job or Execution template."""
    t = obj.get("template", {})
    c = t.get("template", t).get("containers", [])
    return [str(a) for a in (c[0].get("args") or [])] if c else []


def update(
    read: Any, write: Any, bucket: str, change: Any, *, force: bool = False
) -> Any:
    """Reapply a decision on an actual generation conflict, never an unchanged read."""
    previous = None
    while True:
        record = read(bucket)
        if record.generation == previous:
            raise DispatchError("GCS state conflict on unchanged generation")
        snapshot = record.data or {"schema": SCHEMA_VERSION}
        data = copy.deepcopy(snapshot)
        result = change(data)
        if data == snapshot and not (force and result):
            return result
        try:
            write(bucket, data, record.generation)
            return result
        except PreconditionFailedError:
            previous = record.generation


def _confirmed(
    active: Record, result: Record, name: str, execution: Record, gcp: Any
) -> bool:
    """Match a controller result to a completed run of our pinned image."""
    containers = execution.get("template", {}).get("containers", [])
    completed = any(
        c.get("type") == "Completed" and c.get("state") == "CONDITION_SUCCEEDED"
        for c in execution.get("conditions", [])
    )
    if not (
        active.get("status") in ("submitted", "submitting")
        and not active.get("rolled_back")
        and result.get("dispatch_id") == active["dispatch_id"]
        and result.get("execution") == name
        and result.get("action") in ("promoted", "noop")
        and containers
        and containers[0].get("args") == [active["dispatch_id"]]
        and execution.get("completionTime")
        and (completed or execution.get("succeededCount", 0) >= 1)
        and execution.get("failedCount", 0) == execution.get("cancelledCount", 0) == 0
    ):
        return False
    pinned, image = active["control_plane"], containers[0].get("image")
    return image == pinned or bool(gcp.matches_execution_image(pinned, image))


def busy(
    state: Record,
    job: Record,
    gcp: Any,
    bucket: str,
    coords: tuple[str, str, str],
    now: datetime,
    cache: dict[str, Record],
) -> bool:
    """Recover a dead owner or interrupted update using one snapshot per execution."""
    journal = gcp.read_state(bucket).data or {}
    owner = journal.get("owner")
    active = state.get("dispatched") or {}
    did = active.get("dispatch_id")
    settled = (
        not did
        or active.get("status") == "failed"
        or (state.get("last_confirmed") or {}).get("dispatch_id") == did
    )
    latest = job.get("latestCreatedExecution") or {}
    name = str(latest.get("name") or "").rsplit("/", 1)[-1]
    done = latest.get("completionTime") or latest.get("completionStatus") in (
        "EXECUTION_SUCCEEDED",
        "EXECUTION_FAILED",
        "EXECUTION_CANCELLED",
    )
    term = (job.get("terminalCondition") or {}).get("state")
    reconciling = job.get("reconciling") or term == "CONDITION_RECONCILING"
    if settled and not owner:
        if reconciling:
            raise DispatchError("Cloud Run update still reconciling")
        if not name or done:
            return False
    timeout = DURATION_RE.fullmatch(job["template"]["template"].get("timeout", ""))
    seconds = float(timeout[1]) if timeout else DEFAULT_TIMEOUT_SECONDS
    requested = active.get("requested_at")
    past = not requested or now >= datetime.fromisoformat(requested) + timedelta(
        seconds=seconds
    )
    before = active.get("pre_patch_latest_execution", "").rsplit("/", 1)[-1]
    if owner:
        if not past and not (name == owner and done):
            return True
        if name and name != owner and not done:
            raise DispatchError("owner differs from active Cloud Run execution")
        name = owner
    elif not settled and (not name or name == before):
        generation = str(job.get("generation"))
        changed = generation != active["pre_patch_generation"]
        if not reconciling:
            if changed and term == "CONDITION_FAILED":
                return False
            if (
                not changed
                and term == "CONDITION_SUCCEEDED"
                and generation == str(job.get("observedGeneration"))
                and active["status"] in ("staging", "submitting")
                and _first_args(job) != [did]
            ):
                return False
        if not past and (
            reconciling or str(job.get("observedGeneration")) != generation
        ):
            return True
        raise DispatchError("unresolved Cloud Run job update")
    elif not past and not done:
        return True
    if name not in cache:
        cache[name] = gcp.get_execution(*coords, name)
    execution = cache[name]
    if not settled and not owner and _first_args(execution) != [did]:
        raise DispatchError("latest execution belongs to a different dispatch")
    if not _execution_terminal(execution):
        if settled and not owner:
            raise DispatchError("live execution without a dispatch record")
        return True
    if owner:

        def release(data: Record) -> None:
            """Release the terminal owner and retain cleanup handles."""
            if data.get("owner") == owner:
                data["owner"] = None
            elif data.get("owner"):
                raise DispatchError("journal changed owner")

        update(gcp.read_state, gcp.write_state, bucket, release)
    if not settled and _confirmed(
        active, journal.get("result") or {}, name, execution, gcp
    ):
        state["last_confirmed"] = active.copy()
    return False


def deploy_run() -> int:
    """Read the Deploy workflow sequence, distinct from the Build run number."""
    return int(os.environ.get("GITHUB_RUN_NUMBER", "0"))


def _blocked_reason(
    target: Record,
    refs: tuple[Record, Record],
    state: Record,
    root: Path,
) -> str | None:
    """Return a skip reason if *target* is superseded or held by a rollback."""
    rollback = state.get("rollback") or {}
    if rollback.get("run_number") and deploy_run() <= rollback["run_number"]:
        return "rollback-held"
    t_rec, w_rec = _order_record(target), rollback.get("watermark")
    if w_rec and (
        t_rec == w_rec
        or (
            t_rec is not None
            and "release_id" not in w_rec
            and t_rec["public_sha"] == w_rec["public_sha"]
        )
        or is_older_target(target, w_rec, repo_root=root)
    ):
        return "rollback-held"
    if any(
        ref and is_older_target(target, ref, repo_root=root)
        for ref in (*refs, state.get("last_accepted"))
    ):
        return "superseded"
    return None


def _verify_saved_target(saved: Record | None, history: Any) -> Record | None:
    """Check a saved target against its public Build provenance before reuse."""
    if not saved or not saved.get("release_id"):
        return None
    raw = history.verify_release(str(saved["release_id"]))
    if raw is None:
        return None
    try:
        verified = parse_selected_target(raw)
    except DispatchError:
        return None
    if verified is None:
        return None
    if any(saved.get(k) != verified[k] for k in TARGET_KEYS):
        return None
    if verified["recipe_tree"] and saved.get("recipe_tree") not in (
        "",
        verified["recipe_tree"],
    ):
        return None
    return verified


def choose_target(
    candidate: Record,
    state: Record,
    refs: tuple[Record, Record],
    root: Path,
    history: Any,
) -> tuple[Record | None, str]:
    """Preserve an eligible newer recipe across older app fallback selections."""
    blocked = _blocked_reason(candidate, refs, state, root)
    saved = state.get("queued") or state.get("dispatched") or {}
    confirmed = state.get("last_confirmed") or {}
    if (
        saved.get("dispatch_id") != confirmed.get("dispatch_id")
        and not saved.get("rolled_back")
        and saved.get("release_id")
        and (blocked or is_older_target(candidate, saved, repo_root=root))
        and not _blocked_reason(saved, refs, state, root)
        and (verified := _verify_saved_target(saved, history))
    ):
        return verified, "saved_queued"
    if blocked:
        return None, blocked
    return candidate, "selected"


def _cached_unchanged(
    target: Record, state: Record | None, shell: str, ca: str
) -> bool:
    """Return True when cached private SHA proves inputs unchanged without checkout."""
    conf = (state or {}).get("last_confirmed") or {}
    if type(conf.get("baker_version")) is not int:
        return False
    if conf.get("shell_digest") != shell or conf.get("ca_key_version") != ca:
        return False
    priv, tree = target["private_sha"], target.get("recipe_tree") or ""
    if conf.get("private_sha") == priv:
        return not tree or tree == conf.get("recipe_tree")
    cached = (state or {}).get("verified_private") or {}
    return (
        cached.get("private_sha") == priv
        and cached.get("baker_version") == conf.get("baker_version")
        and cached.get("recipe_tree") == conf.get("recipe_tree")
        and (not tree or tree == conf.get("recipe_tree"))
    )


def _history_refs(history: Any) -> tuple[Record, Record]:
    """Combine main-vm-release SHAs and payloads into orderable dicts."""
    s_sha, s_pay = history.latest_success()
    n_sha, n_pay = history.newest_attempt()
    a = {**s_pay, "commit": s_pay.get("commit") or s_sha} if (s_sha or s_pay) else {}
    b = {**n_pay, "commit": n_pay.get("commit") or n_sha} if (n_sha or n_pay) else {}
    return a, b


def _job_coords(gcp: Any, ctx: DispatchContext) -> tuple[str, str, str] | None:
    """Read (project, region, job_name) from main VM metadata."""
    meta = gcp.get_vm_metadata(ctx.project, ctx.zone, ctx.instance)
    job = meta.get("ge-sandbox-bake-job", "").strip()
    region = meta.get("ge-sandbox-bake-region", "").strip()
    return (ctx.project, region, job) if (job and region) else None
