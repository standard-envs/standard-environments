"""CLI entrypoint and orchestration for the Cloud Run sandbox-base bake dispatch."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.sandbox_bake_state import (  # noqa: E402
    _blocked_reason,
    _cached_unchanged,
    _history_refs,
    _job_coords,
    _order_record,
    _verify_saved_target,
    busy,
    choose_target,
    deploy_run,
    newest_order,
    parse_selected_target,
    update,
)
from scripts.sandbox_bake_transport import (  # noqa: E402
    INPUT_KEYS,
    TARGET_KEYS,
    DispatchContext,
    DispatchError,
    DispatchResult,
    GcpHttp,
    HttpStatusError,
    PreconditionFailedError,
    Record,
    ScriptReleaseHistory,
    StateRecord,
    build_patch_body,
    hosted_controller_present,
    job_ca_key_version,
    prepare_hosted_input,
    read_baker_version,
    read_shell_digest,
    redact,
)

__all__ = [
    "PreconditionFailedError",
    "StateRecord",
    "plan_dispatch",
    "execute_dispatch",
    "apply_rollback",
    "main",
]


def _commit(gcp: Any, bucket: str, change: Any) -> Any:
    """Apply a decision to the baker-unwritable record."""
    return update(gcp.read_deployer_state, gcp.write_deployer_state, bucket, change)


def _handoff(
    gcp: Any, bucket: str, desired: Record | None, *, rollback: bool = False
) -> bool:
    """Read the journal generation before checking authority on every CAS attempt."""

    def publish(journal: Record) -> bool:
        """Publish intent while the reservation or its invalidation is current."""
        state = gcp.read_deployer_state(bucket).data or {}
        active = state.get("dispatched") or {}
        if desired is None:
            if not state.get("queued") and not (
                rollback and (not active or active.get("rolled_back"))
            ):
                return False
        elif (
            state.get("queued")
            or active.get("rolled_back")
            or active.get("dispatch_id") != desired["dispatch_id"]
            or journal.get("owner")
        ):
            return False
        journal["desired"] = desired
        return True

    # Even an empty journal must invalidate a pending publication on rollback.
    return bool(
        update(gcp.read_state, gcp.write_state, bucket, publish, force=rollback)
    )


def plan_dispatch(
    *,
    selected_raw: str,
    ctx: DispatchContext,
    gcp: Any,
    history: Any,
    now: datetime | None = None,
) -> DispatchResult:
    """Resolve the exact pair before granting private checkout access."""
    candidate = parse_selected_target(json.loads(selected_raw or "null"))
    if candidate is None:
        return DispatchResult("skipped", "public-only release (no hosted pair)")
    return _decide(candidate, ctx, gcp, history, now or datetime.now(UTC))


def execute_dispatch(
    *,
    target_raw: str,
    hosted_root: Path,
    ctx: DispatchContext,
    gcp: Any,
    history: Any,
    now: datetime | None = None,
    token_factory: Any = None,
) -> DispatchResult:
    """Recheck the selection, reserve its input and submit one Cloud Run update."""
    target = json.loads(target_raw)
    if target.get("source") == "saved_queued":
        target = _verify_saved_target(target, history)
        if target is None:
            return DispatchResult(
                "failed",
                "queued target failed Build provenance verification",
                exit_code=1,
            )
    if not hosted_controller_present(hosted_root, target["private_sha"]):
        return DispatchResult("skipped", "pre-controller hosted revision")
    return _decide(
        target, ctx, gcp, history, now or datetime.now(UTC), hosted_root, token_factory
    )


def _decide(
    candidate: Record,
    ctx: DispatchContext,
    gcp: Any,
    history: Any,
    now: datetime,
    hosted: Path | None = None,
    token_factory: Any = None,
) -> DispatchResult:
    """Check release order and recover executions before checkout and staging."""
    coords = _job_coords(gcp, ctx)
    if coords is None:
        return DispatchResult("skipped", "main VM metadata names no sandbox bake job")
    job = gcp.get_job(*coords)
    ca, refs = job_ca_key_version(job), _history_refs(history)
    root, bucket = ctx.repo_root, ctx.bucket
    cache: dict[str, Record] = {}
    mk = token_factory or (lambda: uuid.uuid4().hex)
    if hosted:
        private = candidate["private_sha"]
        tree, payload = prepare_hosted_input(
            hosted,
            private,
            candidate["public_sha"],
            candidate.get("recipe_tree") or None,
        )
        version = read_baker_version(hosted, private)
        did, token = f"{candidate['release_id']}-{mk()[:12]}", f"sbx-{mk()[:32]}"

    def decide(state: Record) -> DispatchResult:
        """Select a target, or reserve staging only after checking its actual inputs."""
        if hosted:
            target = candidate
            if reason := _blocked_reason(candidate, refs, state, root):
                return DispatchResult("skipped", reason)
        else:
            selected, source = choose_target(candidate, state, refs, root, history)
            if not selected:
                return DispatchResult("skipped", source)
            target = selected
        shell = read_shell_digest(root, target["public_sha"])
        try:
            running = busy(state, job, gcp, bucket, coords, now, cache)
        except DispatchError as exc:
            return DispatchResult("ambiguous", redact(str(exc)), exit_code=1)
        inputs = {k: target[k] for k in TARGET_KEYS} | {
            "shell_digest": shell,
            "ca_key_version": ca,
        }
        if not hosted:
            pending = state.get("queued") or state.get("dispatched") or {}
            if running and all(pending.get(k) == v for k, v in inputs.items()):
                return DispatchResult("busy", "execution in progress")
            if running or not _cached_unchanged(target, state, shell, ca):
                return DispatchResult(
                    "checkout",
                    f"staging {target['release_id']} ({source})",
                    needs_checkout=True,
                    target={**target, "source": source},
                )
        state["last_accepted"] = _order_record(target)
        if state.get("queued"):
            state["queued"] = None
        if not hosted:
            return DispatchResult("skipped", "unchanged cached host bake inputs")
        desired = dict(inputs, dispatch_id=did, recipe_tree=tree, baker_version=version)
        if running:
            state["queued"] = desired
            return DispatchResult(
                "queued", "queued behind active execution", dispatch_id=did
            )
        confirmed = state.get("last_confirmed") or {}
        if all(confirmed.get(k) == desired[k] for k in INPUT_KEYS):
            state["verified_private"] = {
                k: desired[k] for k in ("private_sha", "recipe_tree", "baker_version")
            }
            return DispatchResult("skipped", "unchanged recipe, shell, CA and baker")
        state["dispatched"] = dict(
            desired,
            status="staging",
            start_token=token,
            rolled_back=False,
            requested_at=now.isoformat(),
            pre_patch_generation=str(job["generation"]),
            pre_patch_latest_execution=(job.get("latestCreatedExecution") or {}).get(
                "name", ""
            ),
        )
        return DispatchResult("stage", "input reserved", target=desired)

    result: DispatchResult = _commit(gcp, bucket, decide)
    if result.outcome in ("queued", "busy"):
        _handoff(gcp, bucket, None)
    if result.outcome != "stage" or not result.target:
        return result
    body = build_patch_body(
        job, image=candidate["control_plane"], dispatch_id=did, start_token=token
    )
    return _submit(gcp, bucket, coords, body, result.target, payload)


def _submit(
    gcp: Any,
    bucket: str,
    coords: tuple[str, str, str],
    body: Record,
    desired: Record,
    payload: bytes,
) -> DispatchResult:
    """Bind the input generation to the reservation and hand it to the controller."""
    did = desired["dispatch_id"]

    def record(**fields: Any) -> bool:
        """Apply a dispatch transition only while the reservation is current."""

        def change(state: Record) -> bool:
            """Leave concurrent rollback and replacement records intact."""
            active = state.get("dispatched") or {}
            if active.get("dispatch_id") != did or active.get("rolled_back"):
                return False
            active.update(fields)
            return True

        return bool(_commit(gcp, bucket, change))

    generation = 0
    try:
        generation = gcp.upload_input(bucket, payload)
        desired.update(
            input_generation=generation,
            input_sha256=hashlib.sha256(payload).hexdigest(),
        )
        if (
            not record(**desired, status="submitting")
            or not _handoff(gcp, bucket, desired)
            or not record()
        ):
            return DispatchResult("skipped", "reservation superseded before PATCH")
        operation = str(gcp.patch_job(*coords, body)["name"])
    except DispatchError as exc:
        error = redact(str(exc))
        definite = (
            isinstance(exc, HttpStatusError)
            and 400 <= exc.status < 500
            and exc.status not in (408, 429)
        )
        with contextlib.suppress(DispatchError):
            record(
                error=error,
                **({"status": "failed"} if not generation or definite else {}),
            )
        return DispatchResult(
            "failed", error, dispatch_id=did, input_generation=generation, exit_code=1
        )
    with contextlib.suppress(DispatchError):
        record(status="submitted", operation=operation)
    return DispatchResult(
        "accepted",
        "Cloud Run update accepted (not bake completion)",
        dispatch_id=did,
        operation=operation,
        input_generation=generation,
    )


def apply_rollback(
    *,
    rollback_raw: str,
    bucket: str,
    gcp: Any,
    history: Any,
    repo_root: Path = REPO_ROOT,
    now: datetime | None = None,
) -> DispatchResult:
    """Invalidate automatic intent and leave cleanup to the active owner."""
    target = _order_record(json.loads(rollback_raw or "{}"))
    refs = _history_refs(history)

    def invalidate(state: Record) -> None:
        """Keep both the highest Build order and the latest Deploy workflow number."""
        prior = state.get("rollback") or {}
        active = state.get("dispatched")
        pool = [
            prior.get("watermark"),
            state.get("last_accepted"),
            state.get("queued"),
            active,
            state.get("last_confirmed"),
            target,
            *refs,
        ]
        state["rollback"] = dict(
            target=target,
            recorded_at=(now or datetime.now(UTC)).isoformat(),
            watermark=newest_order(pool, repo_root=repo_root),
            run_number=max(deploy_run(), prior.get("run_number", 0)),
        )
        state["queued"] = None
        if active:
            active["rolled_back"] = True

    _commit(gcp, bucket, invalidate)
    _handoff(gcp, bucket, None, rollback=True)
    return DispatchResult(
        "rollback_invalidated", "invalidated pending automatic intent"
    )


def write_summary(summary_path: Path | None, result: DispatchResult) -> None:
    """Append a redacted Markdown summary for the sandbox-base Deploy job."""
    if summary_path is None:
        return
    lines = [
        "### Sandbox base host image bake",
        f"- **Outcome:** `{result.outcome}`",
        f"- **Detail:** {redact(result.reason)}",
    ]
    extras = (
        ("Dispatch ID", result.dispatch_id),
        ("Input generation", str(result.input_generation or "")),
        ("Operation", redact(result.operation)),
    )
    lines.extend(f"- **{k}:** `{v}`" for k, v in extras if v)
    with summary_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _write_plan_output(path: Path | None, res: DispatchResult) -> None:
    """Write GitHub Actions step outputs for plan_dispatch."""
    if path is None:
        return
    flag = "true" if res.needs_checkout else "false"
    lines = [f"outcome={res.outcome}", f"needs_checkout={flag}"]
    if res.needs_checkout and res.target:
        t = res.target
        for key in ("private_sha", "private_repository", "public_sha"):
            lines.append(f"{key}={t[key]}")
        lines.append(f"target={json.dumps(t, separators=(',', ':'))}")
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _dispatch_cli(args: argparse.Namespace, token: str) -> DispatchResult:
    """Run the workflow step using its OIDC access token."""
    gcp = GcpHttp(token)
    hist = ScriptReleaseHistory(REPO_ROOT)
    if args.command == "rollback":
        raw_rb = os.environ.get("ROLLBACK", "")
        return apply_rollback(
            rollback_raw=raw_rb,
            bucket=args.bucket,
            gcp=gcp,
            history=hist,
            repo_root=REPO_ROOT,
        )
    ctx = DispatchContext(
        args.project, args.zone, args.instance, args.bucket, REPO_ROOT
    )
    if args.command == "plan":
        raw_sel = os.environ.get("SELECTED", "")
        res = plan_dispatch(selected_raw=raw_sel, ctx=ctx, gcp=gcp, history=hist)
        _write_plan_output(args.output, res)
        return res
    raw_tgt = os.environ.get("TARGET", "")
    return execute_dispatch(
        target_raw=raw_tgt, hosted_root=args.hosted_dir, ctx=ctx, gcp=gcp, history=hist
    )


def main(argv: list[str] | None = None) -> int:
    """Run plan, dispatch, or rollback using GCP_ACCESS_TOKEN from OIDC auth."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "dispatch", "rollback"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--bucket", required=True)
        cmd.add_argument("--summary", type=Path, default=None)
        if name in ("plan", "dispatch"):
            for flag in ("--project", "--zone", "--instance"):
                cmd.add_argument(flag, required=True)
        if name == "plan":
            cmd.add_argument("--output", type=Path, default=None)
        elif name == "dispatch":
            cmd.add_argument("--hosted-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    token = os.environ.get("GCP_ACCESS_TOKEN", "")
    if not token:
        res = DispatchResult("failed", "missing GCP_ACCESS_TOKEN", exit_code=1)
    else:
        try:
            res = _dispatch_cli(args, token)
        except Exception as exc:
            res = DispatchResult("failed", redact(str(exc)), exit_code=1)
    write_summary(args.summary, res)
    msg = redact(res.reason)
    if res.exit_code:
        print(f"::warning title=Sandbox base bake {res.outcome}::{msg}")
    else:
        print(f"sandbox-base {res.outcome}: {msg}")
    return res.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
