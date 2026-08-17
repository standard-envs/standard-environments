"""`ge-ingest` -- load a Harbor dataset or job output into the index.

    ge-ingest dataset /path/to/harbor/apex-agents/tasks
    ge-ingest job     /path/to/jobs/2026-08-17__15-41-37

A CLI rather than a one-off script because this is not a one-off: the corpus
grows, jobs finish, and a job snapshotted mid-flight has to be re-read once its
trials land. Both commands are idempotent, so "run it again" is always the right
answer and never a dangerous one.

`--dry-run` verifies digests and reports what would happen without writing a row
or a byte. On a dataset that is the honest first move -- it answers "does our
content digest agree with Harbor's across this whole corpus" before committing
gigabytes to storage, and that question is worth more than the import itself.

`--limit N` takes the first N tasks or trials in manifest order. Deterministic
rather than sampled, so `--limit 5` twice means the same five.

argparse rather than typer: `ge-api` has no CLI framework in its dependencies
and this does not justify adding one.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import sqlalchemy as sa

from ge_api.db.session import dispose_engine, session_scope
from ge_api.db.tables import User
from ge_api.services.ingest import (
    DatasetIngestReport,
    DigestMismatchError,
    IngestError,
    JobIngestReport,
    ingest_dataset,
    ingest_job,
)
from ge_core.adapters.factory import build_object_storage
from ge_core.config import get_settings
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role

#: Imports are platform actions, not contributions, so they are owned by an
#: admin by default. `tasks.contributor_id` is a foreign key and something has
#: to sit there; attributing a benchmark corpus to a contributor would also make
#: it look like work someone is owed money for.
DEFAULT_OWNER = "dev-admin"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ge-ingest",
        description="Load a Harbor dataset or job output into the platform index.",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Log every progress line."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("path", type=Path)
    common.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N entries, in manifest order.",
    )
    common.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify and report without writing anything.",
    )
    common.add_argument(
        "--commit-every",
        type=int,
        default=25,
        help=(
            "Commit every N tasks so an interrupted run resumes rather than "
            "rolling back (default: 25). 0 for a single transaction."
        ),
    )
    common.add_argument(
        "--as-user",
        default=DEFAULT_OWNER,
        help=f"user_id to attribute the import to (default: {DEFAULT_OWNER}).",
    )

    dataset = sub.add_parser(
        "dataset",
        parents=[common],
        help="Ingest a Harbor dataset directory (dataset.toml + task dirs).",
    )
    dataset.add_argument(
        "--allow-digest-drift",
        action="store_true",
        help=(
            "Index tasks whose content disagrees with dataset.toml, under the "
            "digest we computed. For a manifest known to be stale because the "
            "tree moved under it -- never to silence a suspected packer bug."
        ),
    )
    dataset.add_argument(
        "--verify-all",
        action="store_true",
        help=(
            "Rehash every task instead of a seeded sample (SPEC 5.3d). The "
            "default trusts the manifest -- Harbor's own output -- and spot-"
            "checks max(10, 5%%) of entries, because recomputing all of them "
            "means reading the corpus's full logical content to re-derive "
            "numbers we already have."
        ),
    )
    dataset.add_argument(
        "--sample-seed",
        type=int,
        default=0,
        help="Seed for spot-check selection. Fixed so a re-run checks the same tasks.",
    )
    dataset.add_argument(
        "--no-images",
        action="store_true",
        help=(
            "Skip environment-image resolution (SPEC 5.3e). Resolution shells "
            "out to docker; use this where docker is unavailable."
        ),
    )
    dataset.add_argument(
        "--extra-image",
        action="append",
        default=[],
        metavar="REF",
        help=(
            "Record an image the dataset builds but no task declares -- the "
            "grader, which separate-verifier mode builds per task. Repeatable."
        ),
    )
    dataset.add_argument(
        "--provenance",
        choices=[p.value for p in TaskProvenance],
        default=TaskProvenance.BENCHMARK_REFERENCE.value,
        help=(
            "Commercial eligibility of the imported tasks (SPEC 8.6). "
            "Defaults to benchmark_reference, which the database refuses to "
            "let into a listing or a free sample."
        ),
    )

    sub.add_parser(
        "job",
        parents=[common],
        help="Ingest a Harbor job output directory (result.json + trial dirs).",
    )
    return parser


async def _ensure_user(session: sa.orm.Session, user_id: str) -> Principal:
    """Make sure the owning user row exists, since `contributor_id` is an FK.

    Created rather than demanded because there is no auth yet (D2) and a fresh
    development database has no users at all -- failing a hours-long import on a
    missing fixture row would be a poor trade.
    """
    existing = await session.scalar(sa.select(User).where(User.user_id == user_id))
    if existing is None:
        session.add(
            User(user_id=user_id, role=Role.ADMIN, display_name=f"{user_id} (import)")
        )
        await session.flush()
        role = Role.ADMIN
    else:
        role = existing.role
    return Principal(user_id=user_id, role=role, display_name=user_id)


async def _run_dataset(args: argparse.Namespace) -> int:
    storage = build_object_storage(get_settings())
    async with session_scope() as session:
        principal = await _ensure_user(session, args.as_user)
        try:
            report = await ingest_dataset(
                session,
                storage,
                principal,
                args.path,
                limit=args.limit,
                dry_run=args.dry_run,
                provenance=TaskProvenance(args.provenance),
                # Batch commits, so an interrupted import resumes from where it
                # stopped instead of re-packing everything it had already done.
                commit_every=None if args.dry_run else args.commit_every,
                record_images=not args.no_images,
                allow_digest_drift=args.allow_digest_drift,
                verify_all=args.verify_all,
                sample_seed=args.sample_seed,
                extra_images=args.extra_image,
            )
        except DigestMismatchError as exc:
            # Not a stack trace: the message *is* the finding, and it is the
            # one thing about this run anybody needs to read.
            print(f"\nSTOPPED -- digest verification failed\n\n{exc}", file=sys.stderr)
            return 2
    _print_dataset_report(report)
    return 1 if report.failed else 0


async def _run_job(args: argparse.Namespace) -> int:
    storage = build_object_storage(get_settings())
    async with session_scope() as session:
        principal = await _ensure_user(session, args.as_user)
        report = await ingest_job(
            session,
            storage,
            principal,
            args.path,
            limit=args.limit,
            dry_run=args.dry_run,
        )
    _print_job_report(report)
    return 1 if report.failed else 0


def _print_dataset_report(report: DatasetIngestReport) -> None:
    rate = report.digest_match_rate
    print()
    print(f"dataset            {report.dataset_name} {report.dataset_version or ''}")
    print(f"manifest tasks     {report.manifest_task_count}")
    suffix = "  (dry run)" if report.dry_run else ""
    print(f"attempted          {report.attempted}{suffix}")
    # Says which mode ran, so the line can never imply more verification than
    # happened -- "digests: 480/480" after a sampled run would be a lie told by
    # a true number.
    if report.verify_all:
        print(
            f"digests: verified {report.digest_matched}/{report.digest_checked} "
            "(all rehashed)"
        )
    else:
        print(
            f"digests: sample-checked {report.digest_checked}/{report.attempted} "
            "(manifest trusted)"
        )
    if report.digest_checked and rate is not None and rate < 1.0:
        print(
            f"  MISMATCHES       {report.digest_checked - report.digest_matched}"
            f" of {report.digest_checked} sampled"
        )
    print(f"ingested           {report.ingested}")
    if report.ingested_drifted:
        print(
            f"  of which drifted {report.ingested_drifted}  "
            "(manifest stale; indexed under the computed digest)"
        )
    print(f"already indexed    {report.already_indexed}")
    if report.verified_only:
        print(f"would ingest       {report.verified_only}")
    print(f"failed             {report.failed}")
    print(f"bytes stored       {report.bytes_stored / 1e9:.2f} GB")
    print(f"elapsed            {report.elapsed_seconds:.1f}s")
    # Reported beside the match rate on purpose: a mismatch has two possible
    # causes -- our packer is wrong, or the manifest was written by a different
    # Harbor than we pin -- and this is what separates them.
    print(f"harbor version     {report.harbor_version or 'unknown'}")
    if report.dataset_id:
        print(f"dataset row        {report.dataset_id}  {report.content_hash}")
    if report.build_context_digest:
        print(
            f"build context      {report.build_context_bytes / 1e6:.1f} MB  "
            f"{report.build_context_digest}"
        )

    if report.images:
        print(f"\nenvironment images ({len(report.images)}):")
        for reference, resolved in sorted(report.images.items()):
            size = f"{resolved.size_bytes / 1e9:.1f} GB" if resolved.size_bytes else "-"
            detail = resolved.resolution_error or (
                f"{resolved.digest_source.value}  {resolved.resolved_digest}"
            )
            print(f"  {reference}  {size}  {detail}")
        unportable = report.unportable_images
        if unportable:
            # Not a warning about our ingest -- a statement about the package.
            # These images cannot be obtained from the reference as written, so
            # handing someone the bundles alone does not let them run anything.
            print(
                f"\n  NOT PORTABLE: {len(unportable)} of {len(report.images)} "
                "image(s) name no registry, so the bytes exist only on this "
                "machine. The build context above is what makes them "
                "reproducible; push the images to pin them by registry digest."
            )

    problems = [
        o
        for o in report.outcomes
        if o.status in {"failed", "missing", "unparseable", "digest_mismatch"}
    ]
    if problems:
        print(f"\nproblems ({len(problems)}):")
        for outcome in problems[:20]:
            print(f"  [{outcome.status}] {outcome.name}: {outcome.detail}")
        if len(problems) > 20:
            print(f"  ... and {len(problems) - 20} more")


def _print_job_report(report: JobIngestReport) -> None:
    print()
    print(f"job row            {report.job_id or '(dry run)'}")
    print(f"harbor job id      {report.harbor_job_id}")
    print(f"trial dirs         {report.trial_dirs}")
    print(f"trials ingested    {report.ingested}")
    print(f"already indexed    {report.already_indexed}")
    print(f"incomplete         {report.incomplete}")
    print(f"failed             {report.failed}")
    print(f"reward rows        {report.rewards_written}")
    print(f"tasks resolved     {report.tasks_resolved}/{len(report.outcomes)}")
    print(f"elapsed            {report.elapsed_seconds:.1f}s")

    noteworthy = [o for o in report.outcomes if o.status in {"incomplete", "failed"}]
    if noteworthy:
        print(f"\nnot indexed ({len(noteworthy)}):")
        for outcome in noteworthy:
            print(f"  [{outcome.status}] {outcome.trial_name}: {outcome.detail}")
    unresolved = [
        o for o in report.outcomes if o.status == "ingested" and not o.task_resolved
    ]
    if unresolved:
        # Worth surfacing loudly: a trial that does not resolve to a task is a
        # result nobody can attribute, and the usual cause is ingesting the job
        # before the dataset.
        print(f"\ntrials with no matching task ({len(unresolved)}):")
        for outcome in unresolved:
            print(f"  {outcome.trial_name}  task_digest={outcome.task_digest}")


async def _main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        if args.command == "dataset":
            return await _run_dataset(args)
        return await _run_job(args)
    except IngestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
