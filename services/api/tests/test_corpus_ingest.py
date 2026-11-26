"""Corpus ingest: digest verification, resumability, rewards, partial output.

Four properties, in order of how much it would cost to get them wrong.

**Digest verification** is the correctness proof for the whole content-addressed
design (SPEC 2). Harbor writes a digest per task into `dataset.toml`; we
recompute it from the bytes. If those disagree, `trials.task_digest` never
resolves to `tasks.digest`, and nothing downstream works -- so a systematic
disagreement must stop the run loudly rather than produce a plausible-looking
index. Verified for real against the live corpus at 480/480; these tests pin the
behaviour on both sides of the branch, including the abort.

**Idempotence and resumability.** A 100 GB import gets interrupted, so re-running
is the normal case. The second run must skip rather than duplicate, and must
skip *before* re-packing two gigabytes.

**Reward flattening.** `verifier_result.rewards` is a map, and a map inside jsonb
is not queryable across trials. Every key becomes a row, whatever it is named --
a task that adds a dimension must not need a schema change.

**Partial output.** Harbor snapshots a job while trials are still running, so a
job directory legitimately contains trials with no `result.json` -- and, more
awkwardly, trials that finished *grading* after the snapshot and have a
`verifier/reward.json` but still no result document. Neither may crash the
ingest, and neither may be invented into a row.

A fifth test covers the provenance guard: SPEC 8.6 says benchmark content can
never reach a listing without explicit promotion, and "never" means the database
says so, not a route.
"""

from __future__ import annotations

import json
import os
import shutil
import tomllib
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import (
    Agent,
    CostAttribution,
    Dataset,
    EnvironmentImage,
    Job,
    JobServingProvider,
    JobSubmission,
    Listing,
    Model,
    RegistryComponent,
    Task,
    TaskEnvironmentImage,
    TaskRunReturn,
    Trial,
    TrialReward,
)
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.images import ResolvedImage, parse_reference
from ge_api.services.ingest import (
    DigestMismatchError,
    IngestError,
    dataset_content_hash,
    ingest_dataset,
    ingest_job,
    read_dataset_manifest,
)
from ge_api.services.results import _scrubbed
from ge_api.testing import write_bundle
from ge_core.models.catalog import ComponentKind, ImageDigestSource
from ge_core.models.market import (
    DELIVERY_ELIGIBLE_CREDENTIAL_SOURCES,
    CredentialSource,
    LicenseKind,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.scrubber import scrub as shape_scrub

ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)

#: Harbor's job/trial ids are UUIDs and `trials.trial_id` reuses them, so the
#: fixtures use real ones rather than strings that merely look like ids.
JOB_UUID = UUID("78c9a4b6-98b2-411e-a4ce-55ad1a8f965c")


# ---------------------------------------------------------------------------
# fixtures: a Harbor dataset directory and a Harbor job output directory
# ---------------------------------------------------------------------------


def write_dataset(
    root: Path,
    names: list[str],
    *,
    corrupt: set[str] | None = None,
    image: str = "apex-agents-env:0.2.0",
    prepare: Callable[[Path], None] | None = None,
) -> Path:
    """A Harbor dataset directory: `dataset.toml` plus one dir per task.

    Digests in the manifest are the *real* ones, computed the same way Harbor
    does, so a test that expects a match is testing agreement rather than a
    string it just wrote. `corrupt` names tasks whose manifest digest is
    deliberately wrong, which is the only way to exercise the mismatch branch.

    `prepare` runs against each task directory *before* its digest is computed,
    which is the only correct place to add content to a bundle: adding it
    afterwards would leave the manifest describing a tree that no longer exists,
    and the run would refuse the task for drift rather than testing what the
    test is about.
    """
    corrupt = corrupt or set()
    root.mkdir(parents=True, exist_ok=True)
    entries = []
    for name in names:
        task_dir = write_bundle(root / name, name=f"apex-agents/{name}")
        # The apex shape: a prebuilt image the bundle names but does not carry
        # (SPEC 5.3e), rather than an `environment/Dockerfile`.
        toml_path = task_dir / "task.toml"
        declared = f'[environment]\ndocker_image = "{image}"\ncpus = 1'
        toml_path.write_text(
            toml_path.read_text().replace("[environment]\ncpus = 1", declared)
        )
        if prepare is not None:
            prepare(task_dir)
        digest = harbor_content_digest(task_dir)
        if name in corrupt:
            digest = "sha256:" + "0" * 64
        entries.append((f"apex-agents/{name}", digest))

    body = [
        "[dataset]",
        'name = "apex-agents/apex-agents"',
        'version = "1.0.0"',
        'description = "test corpus"',
        "",
    ]
    for qualified, digest in entries:
        body += ["[[tasks]]", f'name = "{qualified}"', f'digest = "{digest}"', ""]
    (root / "dataset.toml").write_text("\n".join(body))
    return root


def write_trial(
    job_dir: Path,
    *,
    trial_name: str,
    task_name: str,
    task_digest: str,
    rewards: dict[str, float] | None = None,
    result: bool = True,
    graded_only: bool = False,
    trial_id: UUID | None = None,
) -> Path:
    """One trial directory.

    `result=False` reproduces a trial Harbor has not finished; `graded_only`
    reproduces the more interesting case -- grading completed *after* the job
    snapshot, so `verifier/reward.json` exists but `result.json` does not.
    """
    trial_dir = job_dir / trial_name
    trial_dir.mkdir(parents=True, exist_ok=True)
    (trial_dir / "lock.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "task": {
                    "name": task_name,
                    "version": "1.0.0",
                    "type": "local",
                    "digest": task_digest,
                    "source": "tasks",
                },
                "environment": {"type": "docker"},
            }
        )
    )
    (trial_dir / "config.json").write_text(
        json.dumps({"trial_name": trial_name, "job_id": str(JOB_UUID)})
    )

    if graded_only or result:
        (trial_dir / "verifier").mkdir(exist_ok=True)
        (trial_dir / "verifier" / "reward.json").write_text(
            json.dumps(rewards or {"mean_score": 1.0, "reward": 1.0})
        )
    if not result:
        return trial_dir

    (trial_dir / "result.json").write_text(
        json.dumps(
            {
                "id": str(trial_id or uuid4()),
                "task_name": f"apex-agents/{task_name}",
                "trial_name": trial_name,
                "trial_uri": f"file://{trial_dir}",
                "task_id": {"path": f"tasks/{task_name}"},
                "source": "tasks",
                "task_checksum": "b6" + "1" * 62,
                "agent_info": {
                    "name": "codex",
                    "version": "0.147.0",
                    "model_info": {"name": "gpt-5.4-mini", "provider": "openai"},
                },
                "agent_result": {
                    "n_input_tokens": 2054299,
                    "n_cache_tokens": 1950592,
                    "n_output_tokens": 29226,
                    "cost_usd": 0.35036565,
                },
                "verifier_result": {
                    "rewards": rewards or {"mean_score": 1.0, "reward": 1.0}
                },
                "verifier_environment_mode": "separate",
                "exception_info": None,
                # Harbor is inconsistent about zoning these; both shapes appear
                # in one real job document, so both appear here.
                "started_at": "2026-08-17T19:45:27.879385Z",
                "finished_at": "2026-08-17T19:54:35.001441",
            }
        )
    )
    return trial_dir


def write_job(job_dir: Path, *, finished: bool = True, n_running: int = 0) -> Path:
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "config.json").write_text(
        json.dumps({"job_name": job_dir.name, "agents": [{"name": "codex"}]})
    )
    (job_dir / "lock.json").write_text(
        json.dumps({"trials": [{"environment": {"type": "docker"}}]})
    )
    (job_dir / "result.json").write_text(
        json.dumps(
            {
                "id": str(JOB_UUID),
                "started_at": "2026-08-17T15:41:38.187844",
                "updated_at": "2026-08-17T19:55:28.975378Z",
                "finished_at": "2026-08-17T19:55:28.975378Z" if finished else None,
                "n_total_trials": 8,
                "stats": {
                    "n_completed_trials": 5,
                    "n_errored_trials": 0,
                    "n_running_trials": n_running,
                    "n_pending_trials": 0,
                    "n_cancelled_trials": 0,
                    "n_retries": 0,
                    "n_input_tokens": 9095455,
                    "n_cache_tokens": 8459520,
                    "n_output_tokens": 94046,
                    "cost_usd": 1.4954916,
                    "evals": {"codex__gpt-5.4-mini__tasks": {"pass_at_k": {}}},
                },
            }
        )
    )
    return job_dir


# ---------------------------------------------------------------------------
# digest verification -- the correctness proof
# ---------------------------------------------------------------------------


async def test_manifest_digests_match_what_we_compute(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The headline property, in miniature.

    Our `harbor_content_digest` must reproduce the digest Harbor recorded for
    every task. Against the real 480-task corpus this holds 480/480; here it is
    pinned so a regression in the packer fails a test rather than a production
    import.
    """
    root = write_dataset(tmp_path / "ds", ["alpha", "beta", "gamma"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert report.digest_checked == 3
    assert report.digest_matched == 3
    assert report.digest_match_rate == 1.0
    assert report.ingested == 3
    assert report.failed == 0


async def test_a_mismatched_digest_is_never_ingested(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A task whose digest we cannot corroborate does not get stored.

    Storing the bytes anyway would make a wrong digest permanent and
    indistinguishable from a right one, and the task would be unrunnable in a
    way nothing later could detect.
    """
    root = write_dataset(tmp_path / "ds", ["alpha", "beta"], corrupt={"beta"})

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert report.ingested == 1
    assert [o.name for o in report.mismatches] == ["apex-agents/beta"]
    assert report.digest_match_rate == 0.5

    indexed = list(await session.scalars(sa.select(Task.name)))
    assert indexed == ["alpha"]


async def test_systematic_mismatch_stops_the_run(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Enough disagreement means our packer is wrong, not the corpus.

    The failure mode this prevents is grinding through 480 tasks and reporting
    a tidy summary of an index that cannot resolve a single trial.
    """
    names = [f"t{i}" for i in range(5)]
    root = write_dataset(tmp_path / "ds", names, corrupt=set(names[:3]))

    with pytest.raises(DigestMismatchError) as excinfo:
        await ingest_dataset(session, bundle_storage, ADMIN, root)

    message = str(excinfo.value)
    # The message must carry a concrete example -- "digests disagree" is not
    # actionable, "this task, these two values" is.
    assert "example:" in message
    assert "manifest:" in message and "computed:" in message


async def test_the_abort_rate_reads_the_manifest_order(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """One stale entry listed last of eleven stays under the rate, wherever its name
    sorts, so the ten good tasks are indexed."""
    names = [f"t{i:02d}" for i in range(1, 11)] + ["t00"]
    root = write_dataset(tmp_path / "ds", names, corrupt={"t00"})

    report = await ingest_dataset(
        session, bundle_storage, ADMIN, root, verify_all=True, record_images=False
    )

    assert report.ingested == 10
    assert [o.name for o in report.mismatches] == ["apex-agents/t00"]


async def test_dry_run_verifies_without_writing(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_dataset(tmp_path / "ds", ["alpha", "beta"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root, dry_run=True)

    assert report.digest_match_rate == 1.0
    assert report.verified_only == 2
    assert report.ingested == 0
    assert report.bytes_stored == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Dataset)) == 0


@pytest.mark.parametrize("indexed", [False, True], ids=["new", "indexed"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["ingest", "dry-run"])
@pytest.mark.parametrize("record_images", [False, True], ids=["no-images", "images"])
async def test_incompatible_compose_is_reported_without_changing_task_content(
    session,
    users,
    bundle_storage,
    tmp_path,
    monkeypatch,
    indexed,
    dry_run,
    record_images,
) -> None:
    """Current Compose refusals survive dry-run and unchanged-digest shortcuts."""

    def with_host_socket(task_dir: Path) -> None:
        """Keep the manifest digest aligned with a real Compose-bearing bundle."""
        (task_dir / "environment" / "docker-compose.yaml").write_text(
            "services:\n  main:\n    image: apex-agents-env:0.2.0\n"
            "    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n"
        )

    root = write_dataset(tmp_path / "ds", ["alpha"], prepare=with_host_socket)
    if indexed:

        def previous_policy(*args, **kwargs) -> None:
            """Represent a stored task admitted before the current Compose policy."""

        with monkeypatch.context() as unchecked:
            unchecked.setattr(
                "ge_api.services.bundles.validate_task_compose", previous_policy
            )
            seeded = await ingest_dataset(
                session, bundle_storage, ADMIN, root, record_images=False
            )
        assert seeded.ingested == 1

    tasks_before = (await session.execute(sa.select(Task.__table__))).mappings().all()
    blobs_before = {
        path.relative_to(tmp_path / "blobs"): path.read_bytes()
        for path in (tmp_path / "blobs").rglob("*")
        if path.is_file()
    }
    report = await ingest_dataset(
        session,
        bundle_storage,
        ADMIN,
        root,
        dry_run=dry_run,
        record_images=record_images,
    )

    assert report.failed == 1
    assert report.ingested == report.already_indexed == report.verified_only == 0
    outcome = report.outcomes[0]
    assert outcome.status == "unparseable"
    assert outcome.detail is not None
    assert "environment/docker-compose.yaml" in outcome.detail
    assert "/var/run/docker.sock" in outcome.detail
    assert outcome.computed_digest == outcome.manifest_digest
    assert outcome.images == []
    assert report.bytes_stored == 0
    assert (await session.execute(sa.select(Task.__table__))).mappings().all() == (
        tasks_before
    )
    assert {
        path.relative_to(tmp_path / "blobs"): path.read_bytes()
        for path in (tmp_path / "blobs").rglob("*")
        if path.is_file()
    } == blobs_before
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(EnvironmentImage))
        == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(TaskEnvironmentImage)
        )
        == 0
    )


async def test_limit_takes_the_first_n_in_manifest_order(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Deterministic, not sampled: `--limit 5` twice means the same five."""
    root = write_dataset(tmp_path / "ds", ["alpha", "beta", "gamma"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root, limit=2)

    assert report.attempted == 2
    assert report.manifest_task_count == 3
    assert sorted(await session.scalars(sa.select(Task.name))) == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# idempotence and resumability
# ---------------------------------------------------------------------------


async def test_re_ingest_skips_instead_of_duplicating(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_dataset(tmp_path / "ds", ["alpha", "beta"])

    first = await ingest_dataset(session, bundle_storage, ADMIN, root)
    second = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert first.ingested == 2 and first.already_indexed == 0
    assert second.ingested == 0 and second.already_indexed == 2
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 2
    # And one dataset row, not two: the manifest content hash is unchanged, so
    # re-importing must not fork the suite a leaderboard refers to.
    assert await session.scalar(sa.select(sa.func.count()).select_from(Dataset)) == 1


async def test_open_authoring_identity_is_not_reported_as_unparseable(
    session, users, bundle_storage, tmp_path: Path, capsys
) -> None:
    from ge_api.cli import _print_dataset_report
    from ge_api.services.authoring import create_or_resume_new_draft

    await create_or_resume_new_draft(
        session,
        bundle_storage,
        Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
        org="apex-agents",
        name="alpha",
    )
    root = write_dataset(tmp_path / "ds", ["alpha"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert report.failed == 1
    assert report.outcomes[0].status == "identity_conflict"
    assert report.outcomes[0].detail == (
        "task identity is unavailable for immutable ingest"
    )
    _print_dataset_report(report)
    assert (
        "[identity_conflict] apex-agents/alpha: "
        "task identity is unavailable for immutable ingest"
    ) in capsys.readouterr().out


async def test_an_org_refusal_reaches_the_ingest_report(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A non-admin `--as-user` ingest into another user's org reports the org reason."""
    from ge_api.services.authoring import create_or_resume_new_draft

    await create_or_resume_new_draft(
        session,
        bundle_storage,
        Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR),
        org="apex-agents",
        name="first",
    )
    root = write_dataset(tmp_path / "ds", ["alpha"])

    report = await ingest_dataset(
        session,
        bundle_storage,
        Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
        root,
    )

    assert report.outcomes[0].status == "identity_conflict"
    assert "not a member" in (report.outcomes[0].detail or "")


async def test_resume_after_interruption_completes_the_rest(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A partial first pass plus a full second pass equals one complete import.

    This is what makes an interrupted hours-long run recoverable by re-running it
    rather than by starting over.
    """
    root = write_dataset(tmp_path / "ds", ["alpha", "beta", "gamma"])

    await ingest_dataset(session, bundle_storage, ADMIN, root, limit=1)
    resumed = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert resumed.already_indexed == 1
    assert resumed.ingested == 2
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 3


async def test_commit_every_makes_partial_work_durable(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Without batch commits, "resumable" is a claim rather than a property.

    The whole import is otherwise one transaction: blobs land in object storage
    as they are written, but a crash rolls back every row, so the next run
    re-packs and re-hashes everything to rediscover work already on disk.

    Simulated by aborting mid-run through the mismatch guard, which raises after
    a batch has been committed. The tasks before the abort must survive it.
    """
    names = [f"t{i}" for i in range(6)]
    # t0-t2 are good, t3-t5 are corrupt. The guard aborts on the third
    # mismatch, at t5 -- by which point the batch boundaries at 2 and 4 have
    # committed all three good tasks.
    root = write_dataset(tmp_path / "ds", names, corrupt=set(names[3:]))

    with pytest.raises(DigestMismatchError):
        await ingest_dataset(session, bundle_storage, ADMIN, root, commit_every=2)

    # The rollback the abort triggers must not reach what was already committed.
    await session.rollback()
    survived = sorted(await session.scalars(sa.select(Task.name)))
    assert survived == ["t0", "t1", "t2"]
    # And the abort still wrote nothing it could not verify.
    assert not await session.scalar(
        sa.select(sa.func.count()).select_from(Task).where(Task.name.in_(names[3:]))
    )


async def test_dataset_content_hash_is_order_independent(tmp_path: Path) -> None:
    """Same tasks at same digests, same hash -- whatever order they arrive in."""
    root = write_dataset(tmp_path / "ds", ["alpha", "beta"])
    _, entries = read_dataset_manifest(root)

    reversed_entries = list(reversed(entries))
    assert dataset_content_hash(entries) == dataset_content_hash(reversed_entries)


def test_manifest_entry_maps_qualified_name_to_directory(tmp_path: Path) -> None:
    """`org/name` in the manifest, `name` on disk. Joining on the wrong one
    finds nothing, which is why this is its own test."""
    root = write_dataset(tmp_path / "ds", ["alpha"])
    _, entries = read_dataset_manifest(root)

    assert entries[0].qualified_name == "apex-agents/alpha"
    assert entries[0].dir_name == "alpha"


# ---------------------------------------------------------------------------
# provenance (SPEC 8.6)
# ---------------------------------------------------------------------------


async def test_imported_tasks_are_tagged_benchmark_reference(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_dataset(tmp_path / "ds", ["alpha"])

    await ingest_dataset(session, bundle_storage, ADMIN, root)

    task = await session.scalar(sa.select(Task))
    assert task.provenance is TaskProvenance.BENCHMARK_REFERENCE


async def test_dataset_ingest_lands_benchmark_tasks_accepted(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_dataset(tmp_path / "ds", ["alpha"])

    await ingest_dataset(session, bundle_storage, ADMIN, root)

    task = await session.scalar(sa.select(Task))
    assert task.state is ReviewState.ACCEPTED


async def test_new_benchmark_version_lands_accepted_and_supersedes(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    await ingest_dataset(
        session, bundle_storage, ADMIN, write_dataset(tmp_path / "v1", ["alpha"])
    )
    changed = write_dataset(
        tmp_path / "v2",
        ["alpha"],
        prepare=lambda task_dir: (task_dir / "instruction.md").write_text("Revised.\n"),
    )

    await ingest_dataset(session, bundle_storage, ADMIN, changed)

    first, second = (
        await session.scalars(sa.select(Task).order_by(Task.version))
    ).all()
    assert (first.version, second.version) == (1, 2)
    assert first.superseded_by_task_id == second.task_id
    assert second.state is ReviewState.ACCEPTED


async def test_benchmark_tasks_cannot_be_listed_for_sale(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The database refuses, not a route.

    SPEC 8.6 requires that benchmark content never reaches a catalog listing
    without explicit promotion. A filter in the listing handler would satisfy
    that until the second write path appeared; this is the version that holds.
    """
    root = write_dataset(tmp_path / "ds", ["alpha"])
    await ingest_dataset(session, bundle_storage, ADMIN, root)
    task = await session.scalar(sa.select(Task))

    session.add(
        Listing(
            task_id=task.task_id,
            contributor_id=users["contributor"],
            title="benchmark task for sale",
            price_usd_cents=50_000,
            license=LicenseKind.NON_EXCLUSIVE,
        )
    )
    with pytest.raises(DBAPIError) as excinfo:
        await session.flush()
    assert "cannot be listed or delivered" in str(excinfo.value)


async def test_promotion_makes_a_task_listable(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Promotion is possible and deliberate -- a guard, not a wall."""
    root = write_dataset(tmp_path / "ds", ["alpha"])
    await ingest_dataset(session, bundle_storage, ADMIN, root)
    task = await session.scalar(sa.select(Task))

    task.provenance = TaskProvenance.CONTRIBUTED
    await session.flush()

    session.add(
        Listing(
            task_id=task.task_id,
            contributor_id=users["contributor"],
            title="promoted task",
            price_usd_cents=50_000,
            license=LicenseKind.NON_EXCLUSIVE,
        )
    )
    await session.flush()
    assert await session.scalar(sa.select(sa.func.count()).select_from(Listing)) == 1


# ---------------------------------------------------------------------------
# job and trial ingest (category A)
# ---------------------------------------------------------------------------


async def test_job_and_trials_land_with_promoted_stats(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_dataset(tmp_path / "ds", ["alpha"])
    await ingest_dataset(session, bundle_storage, ADMIN, root)
    digest = await session.scalar(sa.select(Task.digest))

    job_dir = write_job(tmp_path / "job")
    write_trial(job_dir, trial_name="alpha__aaa", task_name="alpha", task_digest=digest)

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert report.ingested == 1
    job = await session.scalar(sa.select(Job))
    assert job.harbor_job_id == JOB_UUID
    assert job.n_input_tokens == 9095455
    assert job.cost_usd == pytest.approx(1.4954916)
    # `pass_at_k` stays in the payload rather than becoming a column: Harbor
    # computes it, and a column would invite us to recompute and disagree.
    assert "evals" in job.harbor_payload["stats"]
    # A run we did not launch is a record; no Temporal workflow may adopt it.
    submission = await session.get(JobSubmission, job.job_id)
    assert submission.orchestration == "external"

    trial = await session.scalar(sa.select(Trial))
    assert trial.task_digest == digest
    assert trial.task_id == await session.scalar(sa.select(Task.task_id))
    assert trial.agent_name == "codex"
    assert trial.model_provider == "openai"
    assert trial.verifier_environment_mode == "separate"
    assert trial.cost_usd == pytest.approx(0.35036565)
    # The whole validated document survives, not just the columns we promoted.
    assert trial.harbor_payload["task_checksum"].startswith("b6")


async def test_a_trial_for_an_unknown_task_is_still_recorded(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Losing the run is worse than losing the link.

    A trial can legitimately run a bundle we never indexed. `task_id` stays
    NULL and `task_digest` is kept, so the link resolves later if the task
    arrives.
    """
    job_dir = write_job(tmp_path / "job")
    unknown = "sha256:" + "a" * 64
    write_trial(
        job_dir, trial_name="ghost__aaa", task_name="ghost", task_digest=unknown
    )

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert report.ingested == 1
    assert report.tasks_resolved == 0
    trial = await session.scalar(sa.select(Trial))
    assert trial.task_id is None
    assert trial.task_digest == unknown


async def test_ingesting_a_job_before_its_dataset_resolves_on_the_re_run(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Order does not have to be right the first time.

    Importing a job before the tasks it ran leaves `task_id` NULL -- correct,
    since losing the run would be worse than losing the link. Because the trial
    upsert carries `task_id` in its updated values, importing the dataset and
    re-running the job then backfills it. Observed for real: the job's eight
    trials resolved 0/8 before the corpus finished importing and 7/7 after.
    """
    root = write_dataset(tmp_path / "ds", ["alpha"])
    digest = harbor_content_digest(root / "alpha")

    job_dir = write_job(tmp_path / "job")
    write_trial(job_dir, trial_name="alpha__aaa", task_name="alpha", task_digest=digest)

    early = await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert early.tasks_resolved == 0
    assert (await session.scalar(sa.select(Trial))).task_id is None

    await ingest_dataset(session, bundle_storage, ADMIN, root)
    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    task = await session.scalar(sa.select(Task))
    trial = await session.scalar(sa.select(Trial))
    assert trial.task_id == task.task_id
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 1


async def test_rewards_are_flattened_into_queryable_rows(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Every key becomes a row, including per-dimension names we never saw.

    A map inside jsonb cannot answer "every trial that scored below 0.5 on
    accuracy" across trials. Rows can, and a task that adds a dimension must
    not need a schema change to be queryable.
    """
    job_dir = write_job(tmp_path / "job")
    write_trial(
        job_dir,
        trial_name="alpha__aaa",
        task_name="alpha",
        task_digest="sha256:" + "b" * 64,
        rewards={
            "mean_score": 0.75,
            "reward": 0.75,
            "correctness": 1.0,
            "structure": 0.5,
            "quality": 0.25,
        },
    )

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert report.rewards_written == 5
    rows = dict(
        (await session.execute(sa.select(TrialReward.dimension, TrialReward.value)))
        .tuples()
        .all()
    )
    assert rows == {
        "mean_score": 0.75,
        "reward": 0.75,
        "correctness": 1.0,
        "structure": 0.5,
        "quality": 0.25,
    }


async def test_equal_top_level_and_step_dimension_is_idempotent(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    job_dir = write_job(tmp_path / "job")
    trial_dir = write_trial(
        job_dir,
        trial_name="alpha__aaa",
        task_name="alpha",
        task_digest="sha256:" + "b" * 64,
        rewards={"reward": 1.0, "review/quality": 0.8},
    )
    result_path = trial_dir / "result.json"
    result = json.loads(result_path.read_text())
    result["step_results"] = [
        {"step_name": "review", "verifier_result": {"rewards": {"quality": 0.8}}}
    ]
    result_path.write_text(json.dumps(result))

    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    rows = dict(
        (await session.execute(sa.select(TrialReward.dimension, TrialReward.value)))
        .tuples()
        .all()
    )
    assert rows == {"reward": 1.0, "review/quality": 0.8}


async def test_conflicting_top_level_and_step_dimension_is_rejected(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    job_dir = write_job(tmp_path / "job")
    trial_dir = write_trial(
        job_dir,
        trial_name="alpha__aaa",
        task_name="alpha",
        task_digest="sha256:" + "b" * 64,
        rewards={"review/quality": 0.2},
    )
    result_path = trial_dir / "result.json"
    result = json.loads(result_path.read_text())
    result["step_results"] = [
        {"step_name": "review", "verifier_result": {"rewards": {"quality": 0.8}}}
    ]
    result_path.write_text(json.dumps(result))

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert report.failed == 1
    assert report.rewards_written == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 0


async def test_distinct_reward_dimensions_that_redact_identically_are_rejected(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    job_dir = write_job(tmp_path / "job")
    write_trial(
        job_dir,
        trial_name="alpha__aaa",
        task_name="alpha",
        task_digest="sha256:" + "b" * 64,
        rewards={
            "sk-proj-" + "FirstCredential9" * 2: 0.2,
            "sk-proj-" + "SecondCredential8" * 2: 0.8,
        },
    )
    write_trial(
        job_dir,
        trial_name="beta__bbb",
        task_name="beta",
        task_digest="sha256:" + "c" * 64,
        rewards={"quality": 1.0},
    )

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert report.ingested == 1
    assert report.failed == 1
    assert report.rewards_written == 1
    trials = list(await session.scalars(sa.select(Trial)))
    assert [trial.trial_name for trial in trials] == ["beta__bbb"]


async def test_job_re_ingest_is_idempotent_and_refreshes_stats(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Re-reading a job must not duplicate trials, and must move the counters.

    A job snapshotted with three trials still running has counters that are
    stale the moment they are written, so a later read has to update them --
    which is why the job is upserted while trials are insert-or-skip.
    """
    job_dir = write_job(tmp_path / "job", finished=False, n_running=3)
    write_trial(
        job_dir,
        trial_name="alpha__aaa",
        task_name="alpha",
        task_digest="sha256:" + "b" * 64,
        trial_id=UUID("11111111-1111-1111-1111-111111111111"),
    )

    first = await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert first.job_created is True
    assert (await session.scalar(sa.select(Job))).n_running_trials == 3

    # The job finishes; Harbor rewrites result.json.
    write_job(job_dir, finished=True, n_running=0)
    second = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert second.job_created is False
    assert second.ingested == 0
    assert second.already_indexed == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(Job)) == 1
    job = await session.scalar(sa.select(Job))
    assert job.n_running_trials == 0
    assert job.finished_at is not None


async def test_a_re_import_reuses_a_submission_written_after_its_first_lookup(
    session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """An import of the same directory may write the submission after this one's first
    lookup, while it classifies the trials, so the submission is looked up again."""
    from ge_api.services import ingest

    job_dir = write_job(tmp_path / "job", finished=True, n_running=0)
    write_trial(
        job_dir,
        trial_name="alpha__aaa",
        task_name="alpha",
        task_digest="sha256:" + "b" * 64,
        trial_id=UUID("11111111-1111-1111-1111-111111111111"),
    )
    first = await ingest_job(session, bundle_storage, ADMIN, job_dir)
    lookup = ingest._imported_submission
    calls: list[object] = []

    async def before_the_other_import(session, payload):
        """The first lookup runs before the other import writes its row; later ones
        find it."""
        calls.append(payload.get("id"))
        return None if len(calls) == 1 else await lookup(session, payload)

    monkeypatch.setattr(ingest, "_imported_submission", before_the_other_import)

    second = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert second.job_created is False
    assert second.job_id == first.job_id


async def test_agents_and_models_are_interned_not_repeated(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    job_dir = write_job(tmp_path / "job")
    for i in range(3):
        write_trial(
            job_dir,
            trial_name=f"alpha__{i}",
            task_name="alpha",
            task_digest="sha256:" + "b" * 64,
        )

    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert await session.scalar(sa.select(sa.func.count()).select_from(Agent)) == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(Model)) == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 3


# ---------------------------------------------------------------------------
# partial output -- the real corpus has this, so the ingest must survive it
# ---------------------------------------------------------------------------


async def test_incomplete_trials_are_skipped_not_invented(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Three shapes in one directory, which is exactly what the real job had.

    A trial row is keyed by Harbor's `TrialResult.id`; a trial with no result
    document has no such id. Minting one would create a row the real result can
    never reconcile with, turning a re-run from a repair into a duplication.
    """
    digest = "sha256:" + "b" * 64
    job_dir = write_job(tmp_path / "job", finished=False, n_running=2)
    write_trial(job_dir, trial_name="done__aaa", task_name="alpha", task_digest=digest)
    write_trial(
        job_dir,
        trial_name="running__bbb",
        task_name="beta",
        task_digest=digest,
        result=False,
    )
    write_trial(
        job_dir,
        trial_name="graded__ccc",
        task_name="gamma",
        task_digest=digest,
        result=False,
        graded_only=True,
    )

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert report.trial_dirs == 3
    assert report.ingested == 1
    assert report.incomplete == 2
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 1

    # The two incomplete ones are distinguished, because "still running" and
    # "graded but not yet recorded" are different situations.
    details = {
        o.trial_name: o.detail for o in report.outcomes if o.status == "incomplete"
    }
    assert "did not finish" in details["running__bbb"]
    assert "graded but no result.json yet" in details["graded__ccc"]


async def test_a_completed_trial_appears_on_the_next_run(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The payoff of skipping rather than inventing: re-running is the repair."""
    digest = "sha256:" + "b" * 64
    job_dir = write_job(tmp_path / "job", finished=False, n_running=1)
    write_trial(
        job_dir,
        trial_name="late__aaa",
        task_name="alpha",
        task_digest=digest,
        result=False,
        graded_only=True,
    )

    assert (await ingest_job(session, bundle_storage, ADMIN, job_dir)).incomplete == 1

    write_trial(job_dir, trial_name="late__aaa", task_name="alpha", task_digest=digest)
    second = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert second.ingested == 1
    assert second.incomplete == 0


async def test_a_corrupt_result_json_does_not_crash_the_run(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Half-written JSON is expected, not exceptional -- a running job writes
    these files while we read them. It mints nothing; the next run gets it.

    Reported as `unreadable` rather than `incomplete` since 013. Both mint no
    row, so the database state is identical and the news is not: a trial that
    has not finished resolves itself on the next run, and one whose document is
    damaged never will. The corpus had 16 of the second kind being reported as
    the first.
    """
    digest = "sha256:" + "b" * 64
    job_dir = write_job(tmp_path / "job")
    good = write_trial(
        job_dir, trial_name="good__aaa", task_name="alpha", task_digest=digest
    )
    bad = write_trial(
        job_dir, trial_name="bad__bbb", task_name="beta", task_digest=digest
    )
    (bad / "result.json").write_text('{"id": "78c9a4b6-98b2-4')
    assert good.exists()

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert report.ingested == 1
    assert report.unreadable == 1
    assert report.incomplete == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 1


async def test_a_job_directory_without_a_result_is_rejected_clearly(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    empty = tmp_path / "job"
    empty.mkdir()
    with pytest.raises(IngestError, match="result.json"):
        await ingest_job(session, bundle_storage, ADMIN, empty)


async def test_a_directory_without_a_manifest_is_rejected_clearly(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    empty = tmp_path / "ds"
    empty.mkdir()
    with pytest.raises(IngestError, match="dataset.toml"):
        await ingest_dataset(session, bundle_storage, ADMIN, empty)


# ---------------------------------------------------------------------------
# streaming: the property that lets a 2 GB task through at all
# ---------------------------------------------------------------------------


def test_streaming_put_dir_produces_the_same_bytes_as_archive_dir(
    tmp_path: Path,
) -> None:
    """Two sinks, one packer, one digest.

    `put_dir` streams to a temp file so a 168 GB corpus does not pass through
    memory; `archive_dir` buffers. If those ever produced different bytes, the
    same content would land under two addresses and dedup would silently stop
    working -- so this pins them together.
    """
    import asyncio
    import hashlib

    from ge_core.adapters.local_storage import LocalFileStorage

    bundle = write_bundle(tmp_path / "bundle")
    storage = LocalFileStorage(tmp_path / "blobs")

    buffered = LocalFileStorage.archive_dir(bundle)
    streamed = asyncio.run(storage.put_dir(bundle))

    assert streamed.digest == f"sha256:{hashlib.sha256(buffered).hexdigest()}"
    assert streamed.size_bytes == len(buffered)


def test_manifest_round_trips(tmp_path: Path) -> None:
    """The fixture writes TOML Harbor's parser shape accepts -- worth pinning,
    since every digest assertion above rests on it."""
    root = write_dataset(tmp_path / "ds", ["alpha"])
    raw = tomllib.loads((root / "dataset.toml").read_text())

    assert raw["dataset"]["name"] == "apex-agents/apex-agents"
    assert raw["tasks"][0]["name"] == "apex-agents/alpha"
    assert raw["tasks"][0]["digest"].startswith("sha256:")


# ---------------------------------------------------------------------------
# environment images (SPEC 5.3e)
# ---------------------------------------------------------------------------


def write_build_context(root: Path) -> Path:
    """The dataset root's image sources: `environment/` plus `build.sh`.

    Mirrors the apex layout, where these sit one level *above* `tasks/`. Small
    on purpose -- 40 MB in the real corpus against a 20.6 GB image output.
    """
    (root / "environment" / "agent").mkdir(parents=True, exist_ok=True)
    (root / "environment" / "grader").mkdir(parents=True, exist_ok=True)
    (root / "environment" / "agent" / "Dockerfile").write_text("FROM ubuntu:24.04\n")
    (root / "environment" / "grader" / "Dockerfile").write_text("FROM python:3.12\n")
    (root / "build.sh").write_text("#!/usr/bin/env bash\necho build\n")
    (root / "unpack-world.sh").write_text("#!/usr/bin/env bash\necho unpack\n")
    (root / "serve-source.sh").write_text("#!/usr/bin/env bash\necho serve\n")
    return root


#: Big enough that a byte count cannot be confused with rounding, small enough
#: that the suite stays fast.
WORLD_PAYLOAD = b"world state\n" * 4096


def write_world(root: Path) -> Callable[[Path], None]:
    """Build `world/` under *root*; return a hook that hardlinks it into a task.

    This is the structural fact the amendment turns on, so the fixture
    reproduces it rather than asserting it in prose: `unpack-world.sh` unpacks a
    world once, and the generator hardlinks each task's `environment/` out of
    that tree. Which is why `world/` holds no byte `tasks/` does not already
    hold, and why storing it is nearly free.

    Falls back to a copy where the filesystem refuses a link, exactly as the
    storage adapter does. The bytes are identical either way, so the layer store
    deduplicates them regardless -- the hardlink is how the *corpus* saves disk,
    not how the *store* saves it.
    """
    world = root / "world" / "worlds" / "world_test"
    (world / "filesystem").mkdir(parents=True, exist_ok=True)
    shared = world / "filesystem" / "shared.bin"
    shared.write_bytes(WORLD_PAYLOAD)

    def link_into(task_dir: Path) -> None:
        target = task_dir / "environment" / "filesystem"
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.link(shared, target / "shared.bin")
        except OSError:  # pragma: no cover -- filesystem-dependent
            shutil.copyfile(shared, target / "shared.bin")

    return link_into


def fake_resolver(**overrides: ResolvedImage):
    """A stand-in for `resolve_image` so tests never depend on a docker daemon.

    Resolution is exercised for real against docker in `test_images.py`; what
    these tests are about is what the ingest *does* with the answer.
    """

    async def _resolve(reference: str) -> ResolvedImage:
        if reference in overrides:
            return overrides[reference]
        repository, tag, host = parse_reference(reference)
        return ResolvedImage(
            reference=reference,
            repository=repository,
            tag=tag,
            registry_host=host,
            resolved_digest="sha256:" + "c" * 64,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
            size_bytes=20_600_000_000,
            resolved_on_host="test-host",
        )

    return _resolve


async def test_declared_image_is_resolved_and_linked_to_the_task(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The link that makes "what does this need to run" a query (SPEC 5.3e).

    A bundle names an image it does not contain, so without this the package is
    a set of task directories nobody can execute.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    root = write_dataset(tmp_path / "ds", ["alpha", "beta"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    # One row for the image, not one per task: all 480 apex tasks name the same
    # image, and resolving it 480 times would be 480 subprocesses for one fact.
    images = list(await session.scalars(sa.select(EnvironmentImage)))
    assert len(images) == 1
    assert images[0].reference == "apex-agents-env:0.2.0"
    assert images[0].tag == "0.2.0"
    assert images[0].size_bytes == 20_600_000_000

    links = list(await session.scalars(sa.select(TaskEnvironmentImage)))
    assert len(links) == 2
    assert {link.role for link in links} == {"agent"}
    assert len(report.images) == 1


async def test_an_unresolvable_image_is_recorded_not_fatal(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """SPEC 5.3e: report, do not fix, and never abandon the other 479 tasks."""
    missing = ResolvedImage(
        reference="apex-agents-env:0.2.0",
        repository="apex-agents-env",
        tag="0.2.0",
        registry_host=None,
        resolution_error="No such image: apex-agents-env:0.2.0",
    )
    monkeypatch.setattr(
        "ge_api.services.ingest.resolve_image",
        fake_resolver(**{"apex-agents-env:0.2.0": missing}),
    )
    root = write_dataset(tmp_path / "ds", ["alpha"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert report.ingested == 1  # the task still landed
    row = await session.scalar(sa.select(EnvironmentImage))
    assert row.resolved_digest is None
    assert row.digest_source is ImageDigestSource.UNRESOLVED
    assert "No such image" in row.resolution_error
    assert report.outcomes[0].unresolved_images == ["apex-agents-env:0.2.0"]


async def test_an_unportable_image_is_surfaced(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A local image ID is precise and useless to anyone else.

    This is the real state of the apex corpus: the images were built locally
    and never pushed, so the reference names no registry and the bytes exist on
    one machine. Reporting it as resolved-and-fine would let a package claim a
    portability it does not have.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    root = write_dataset(tmp_path / "ds", ["alpha"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert len(report.unportable_images) == 1
    assert report.unportable_images[0].registry_host is None
    assert report.unportable_images[0].is_portable is False


async def test_a_registry_qualified_image_is_portable(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    pushed = ResolvedImage(
        reference="ghcr.io/acme/env:1.0",
        repository="ghcr.io/acme/env",
        tag="1.0",
        registry_host="ghcr.io",
        resolved_digest="sha256:" + "d" * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
    )
    monkeypatch.setattr(
        "ge_api.services.ingest.resolve_image",
        fake_resolver(**{"ghcr.io/acme/env:1.0": pushed}),
    )
    root = write_dataset(tmp_path / "ds", ["alpha"], image="ghcr.io/acme/env:1.0")

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert report.unportable_images == []
    row = await session.scalar(sa.select(EnvironmentImage))
    assert row.registry_host == "ghcr.io"
    assert row.digest_source is ImageDigestSource.REGISTRY_DIGEST


async def test_build_context_is_stored_but_image_bytes_are_not(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """SPEC 5.3e requirement 2: the source, not the 20.6 GB output.

    Storing the context is what lets an image be rebuilt rather than only
    pulled -- which matters most here, where it was never pushed anywhere to
    pull it from.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    dataset_root = write_build_context(tmp_path / "corpus")
    root = write_dataset(dataset_root / "tasks", ["alpha"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    component = await session.scalar(
        sa.select(RegistryComponent).where(
            RegistryComponent.kind == ComponentKind.ENVIRONMENT_IMAGE,
            RegistryComponent.name.endswith("-environment"),
        )
    )
    assert component is not None
    assert report.build_context_component_id == component.component_id
    # Small: the build context, never the image. A 20 GB blob here would make
    # the storage layer about images rather than about task content.
    assert 0 < report.build_context_bytes < 1_000_000

    # And the image row points back at the source that produces it.
    image = await session.scalar(sa.select(EnvironmentImage))
    assert image.build_context_component_id == component.component_id


async def test_extra_images_record_what_no_task_declares(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The grader is built per task from `tests/`, so no `task.toml` names it.

    Passed in explicitly rather than scraped out of `build.sh`: parsing a shell
    script for image tags is a guess that breaks the first time it is
    reformatted.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    root = write_dataset(tmp_path / "ds", ["alpha"])

    await ingest_dataset(
        session,
        bundle_storage,
        ADMIN,
        root,
        extra_images=["apex-agents-grader:0.2.0"],
    )

    references = sorted(await session.scalars(sa.select(EnvironmentImage.reference)))
    assert references == ["apex-agents-env:0.2.0", "apex-agents-grader:0.2.0"]
    # The grader is recorded but linked to no task, which is the truth: it is
    # built from each task's own tests/, not declared by any of them.
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(TaskEnvironmentImage)
        )
        == 1
    )


async def test_images_are_linked_on_a_re_run_for_already_indexed_tasks(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A second run must be able to add a link the first could not.

    Exactly the situation this corpus produced: 244 tasks were indexed before
    image recording existed, so the re-run has to repair them rather than skip
    them as already done.
    """
    root = write_dataset(tmp_path / "ds", ["alpha"])
    await ingest_dataset(session, bundle_storage, ADMIN, root, record_images=False)
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(TaskEnvironmentImage)
        )
        == 0
    )

    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    second = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert second.already_indexed == 1
    assert second.ingested == 0
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(TaskEnvironmentImage)
        )
        == 1
    )


@pytest.mark.parametrize(
    ("record_first", "rerun", "batch", "voided"),
    [
        pytest.param(False, ["alpha"], 2, True, id="parent gains a link"),
        pytest.param(False, ["beta"], 2, True, id="fork gains a link"),
        pytest.param(
            False, ["alpha", "beta"], 2, False, id="both gain it in one batch"
        ),
        pytest.param(
            False, ["alpha", "beta"], 1, False, id="both gain it in two batches"
        ),
        pytest.param(True, ["alpha", "beta"], 2, False, id="no link added"),
    ],
)
async def test_a_re_run_leaving_fork_and_parent_bound_differently_drops_their_return(
    session,
    users,
    bundle_storage,
    tmp_path,
    monkeypatch,
    record_first,
    rerun,
    batch,
    voided,
) -> None:
    """A run return drops only when its fork and parent end the import bound to
    different images, however many batches the links landed in."""
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    first = write_dataset(tmp_path / "ds", ["alpha", "beta"])
    await ingest_dataset(
        session, bundle_storage, ADMIN, first, record_images=record_first
    )
    parent, fork = [
        await session.scalar(sa.select(Task).where(Task.name == name))
        for name in ("alpha", "beta")
    ]
    assert parent is not None and fork is not None
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            fork_digest=fork.digest,
            parent_task_id=parent.task_id,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
    )

    await ingest_dataset(
        session,
        bundle_storage,
        ADMIN,
        write_dataset(tmp_path / "again", rerun),
        commit_every=batch,
    )

    returns = (await session.scalars(sa.select(TaskRunReturn))).all()
    assert (returns == []) is voided


async def test_the_same_tag_resolving_to_new_bytes_is_a_new_row(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Tags are mutable; that is the whole reason to resolve them.

    A rebuilt image under the same tag must not overwrite the row the earlier
    trials were run against, or those trials would silently claim to have run
    against bytes they never saw.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    root = write_dataset(tmp_path / "ds", ["alpha"])
    await ingest_dataset(session, bundle_storage, ADMIN, root)

    rebuilt = ResolvedImage(
        reference="apex-agents-env:0.2.0",
        repository="apex-agents-env",
        tag="0.2.0",
        registry_host=None,
        resolved_digest="sha256:" + "e" * 64,
        digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
    )
    monkeypatch.setattr(
        "ge_api.services.ingest.resolve_image",
        fake_resolver(**{"apex-agents-env:0.2.0": rebuilt}),
    )
    root2 = write_dataset(tmp_path / "ds2", ["beta"])
    await ingest_dataset(session, bundle_storage, ADMIN, root2)

    digests = sorted(
        d for d in await session.scalars(sa.select(EnvironmentImage.resolved_digest))
    )
    assert len(digests) == 2


# ---------------------------------------------------------------------------
# digest drift -- the manifest going stale under a live corpus
# ---------------------------------------------------------------------------


async def test_drift_is_refused_by_default(
    session, users, bundle_storage, tmp_path
) -> None:
    root = write_dataset(tmp_path / "ds", ["alpha"], corrupt={"alpha"})

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert report.ingested == 0
    assert len(report.mismatches) == 1


async def test_allowed_drift_indexes_under_the_computed_digest(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A stale manifest must not permanently block ingest.

    Observed for real: the corpus was edited under a `dataset.toml` that was
    not regenerated, so every digest disagreed. The content on disk is still
    the truth about the task -- it is the manifest that is behind -- so the
    task is indexed under the digest we computed and the drift is reported
    rather than hidden in a success count.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    root = write_dataset(tmp_path / "ds", ["alpha"], corrupt={"alpha"})

    report = await ingest_dataset(
        session, bundle_storage, ADMIN, root, allow_digest_drift=True
    )

    assert report.ingested == 1
    assert report.ingested_drifted == 1
    task = await session.scalar(sa.select(Task))
    # Indexed under what the bytes actually hash to, never under the stale
    # manifest value -- storing the latter would make the index a lie.
    assert task.digest == harbor_content_digest(root / "alpha")
    assert task.digest != "sha256:" + "0" * 64


# --- sampled digest verification (ticket 004) ------------------------------
#
# SPEC 5.3d: the manifest is Harbor's own output and is the authority for an
# imported corpus. Recomputing every digest means reading the corpus's full
# logical content -- ~168 GB for apex once hardlinks expand -- to re-derive
# numbers we already have. A seeded sample keeps determinism requirements off
# the import path without trusting blindly.


def test_sample_is_seeded_and_sized() -> None:
    from ge_api.services.ingest import select_digest_sample

    # Floor of 10 dominates below 200 entries; 5% above it.
    assert len(select_digest_sample(3)) == 3
    assert len(select_digest_sample(100)) == 10
    assert len(select_digest_sample(480)) == 24
    assert select_digest_sample(0) == frozenset()

    # Seeded: a re-run checks the same tasks. Unseeded, a passing import would
    # be unreproducible and an intermittent mismatch would look like a flaky
    # packer -- the exact confusion ticket 001 exists to end.
    assert select_digest_sample(480) == select_digest_sample(480)
    assert select_digest_sample(480, seed=1) != select_digest_sample(480)


async def test_sampled_mismatch_aborts_the_run(
    session, bundle_storage, tmp_path: Path
) -> None:
    """A manifest right for 9 of 10 and wrong for the tenth must abort.

    Not skip the one task: a sampled mismatch is evidence about the *manifest*,
    so continuing would write nine rows keyed to digests nothing corroborated.
    """
    names = [f"task{i:02d}" for i in range(10)]
    # Every entry is in the sample at this size (floor of 10), so the corrupt
    # one is certain to be drawn -- the test asserts the abort, not the odds.
    root = write_dataset(tmp_path / "corpus", names, corrupt={"task07"})

    with pytest.raises(DigestMismatchError):
        await ingest_dataset(session, bundle_storage, ADMIN, root, dry_run=True)


async def test_unsampled_tasks_are_trusted_not_rehashed(
    session, bundle_storage, tmp_path: Path
) -> None:
    """Outside the sample the manifest digest is taken as identity.

    The report must say so: `digest_checked` counts only tasks whose bytes were
    actually read, so a summary can never imply more verification than happened.
    """
    names = [f"task{i:02d}" for i in range(30)]
    root = write_dataset(tmp_path / "corpus", names)

    report = await ingest_dataset(session, bundle_storage, ADMIN, root, dry_run=True)

    assert report.sampled == 10, "max(10, 5% of 30) is 10"
    assert report.digest_checked == 10, "only sampled tasks are rehashed"
    assert report.digest_matched == 10
    assert report.attempted == 30
    trusted = [o for o in report.outcomes if o.digest_trusted]
    assert len(trusted) == 20
    # A trusted digest is still the task's identity -- it is just not evidence.
    assert all(o.computed_digest == o.manifest_digest for o in trusted)


async def test_verify_all_restores_full_rehashing(
    session, bundle_storage, tmp_path: Path
) -> None:
    names = [f"task{i:02d}" for i in range(30)]
    root = write_dataset(tmp_path / "corpus", names)

    report = await ingest_dataset(
        session, bundle_storage, ADMIN, root, dry_run=True, verify_all=True
    )

    assert report.verify_all is True
    assert report.digest_checked == 30
    assert not any(o.digest_trusted for o in report.outcomes)


async def test_entry_without_a_digest_is_always_recomputed(
    session, bundle_storage, tmp_path: Path
) -> None:
    """Trusting an absent value is not trusting the manifest, it is inventing one."""
    names = [f"task{i:02d}" for i in range(30)]
    root = write_dataset(tmp_path / "corpus", names)
    manifest = root / "dataset.toml"
    # Strip the digest from one entry that the sample would not have drawn.
    lines = manifest.read_text().splitlines()
    out, drop_next_digest = [], False
    for line in lines:
        if line == 'name = "apex-agents/task29"':
            drop_next_digest = True
            out.append(line)
            continue
        if drop_next_digest and line.startswith("digest = "):
            drop_next_digest = False
            continue
        out.append(line)
    manifest.write_text("\n".join(out))

    report = await ingest_dataset(session, bundle_storage, ADMIN, root, dry_run=True)

    stripped = next(o for o in report.outcomes if o.name.endswith("task29"))
    assert stripped.digest_trusted is False
    assert stripped.computed_digest is not None


# ---------------------------------------------------------------------------
# the package beside the bundles (ticket 006 amendment)
# ---------------------------------------------------------------------------


async def test_the_whole_package_is_stored_not_just_the_bundles(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """480 bundles are a catalogue; the package is what makes them runnable.

    A recipient needs three things the bundles do not carry: the build context
    that produces the image they all name, the world source that regenerates
    them and feeds the `apex-import` path, and the scripts that drive both.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    dataset_root = write_build_context(tmp_path / "corpus")
    link_world = write_world(dataset_root)
    root = write_dataset(dataset_root / "tasks", ["alpha", "beta"], prepare=link_world)

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert {part.name for part in report.parts} == {"environment", "world", "scripts"}
    # One catalogue row per part, so a recipient can fetch the world without
    # also pulling the build context.
    names = set(
        (
            await session.scalars(
                sa.select(RegistryComponent.name).where(
                    RegistryComponent.kind == ComponentKind.ENVIRONMENT_IMAGE
                )
            )
        ).all()
    )
    assert names == {
        "apex-agents-environment",
        "apex-agents-world",
        "apex-agents-scripts",
    }
    assert all(part.component_id is not None for part in report.parts)


async def test_root_scripts_are_stored_not_merely_noted(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The gap that mattered most for its size: ~2 KB, previously unrecoverable.

    `build.sh` carries the two `docker build` invocations, the two image tags,
    and the `.dockerignore` it writes before building. None of it is derivable
    from `environment/`, and recording that the file *existed* -- which is what
    we did -- preserves none of it.

    Discovered rather than named, so `unpack-world.sh` and `serve-source.sh`
    come along without anyone having listed them.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    dataset_root = write_build_context(tmp_path / "corpus")
    root = write_dataset(dataset_root / "tasks", ["alpha"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    scripts = next(part for part in report.parts if part.name == "scripts")
    assert scripts.file_count == 3

    out = tmp_path / "restored"
    await bundle_storage.extract_dir(scripts.digest, out)
    assert sorted(p.name for p in out.iterdir()) == [
        "build.sh",
        "serve-source.sh",
        "unpack-world.sh",
    ]
    assert (out / "build.sh").read_text() == "#!/usr/bin/env bash\necho build\n"


async def test_storing_the_world_costs_nothing_it_shares_with_the_bundles(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The measurement the amendment rests on, at fixture scale.

    The audit read `world/` as 11 GB of uningested content. It is not: `du`
    deduplicates hardlinks only within one invocation, and the generator
    hardlinks every task's `environment/` out of a world tree. Layers key on
    content, so once the bundles are stored the world's bytes are already there.

    Asserted as *newly stored bytes*, which is what `put_dir_layered` returns --
    the world part must report zero while still describing a real file.
    """
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    dataset_root = write_build_context(tmp_path / "corpus")
    link_world = write_world(dataset_root)
    root = write_dataset(dataset_root / "tasks", ["alpha", "beta"], prepare=link_world)

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    world = next(part for part in report.parts if part.name == "world")
    assert world.layered is True
    assert world.file_count == 1
    # Not "small" -- zero. Every byte arrived inside a bundle first.
    assert world.bytes_stored == 0

    # And it is genuinely retrievable, not merely accounted for.
    out = tmp_path / "world-out"
    await bundle_storage.materialise_dir(world.digest, out)
    assert (
        out / "worlds" / "world_test" / "filesystem" / "shared.bin"
    ).read_bytes() == (WORLD_PAYLOAD)


async def test_a_dataset_without_a_package_is_not_an_error(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A bare `tasks/` directory is a normal handover, not a broken one."""
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    root = write_dataset(tmp_path / "bare" / "tasks", ["alpha"])

    report = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert report.parts == []
    assert report.build_context_component_id is None
    assert report.ingested == 1


async def test_re_running_reuses_the_package_components(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Idempotent on digest, like everything else here (ticket 006 acceptance)."""
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    dataset_root = write_build_context(tmp_path / "corpus")
    link_world = write_world(dataset_root)
    root = write_dataset(dataset_root / "tasks", ["alpha"], prepare=link_world)

    first = await ingest_dataset(session, bundle_storage, ADMIN, root)
    second = await ingest_dataset(session, bundle_storage, ADMIN, root)

    assert [p.component_id for p in first.parts] == [
        p.component_id for p in second.parts
    ]
    total = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RegistryComponent)
        .where(RegistryComponent.kind == ComponentKind.ENVIRONMENT_IMAGE)
    )
    assert total == 3


# ---------------------------------------------------------------------------
# category A properties, over real captured Harbor output (ticket 013)
# ---------------------------------------------------------------------------
#
# The fixtures under `tests/data/harbor_job_*` are the JSON documents from two
# real `harbor run` jobs, copied verbatim: the job's `result.json`, `lock.json`
# and `config.json`, and per trial its `lock.json`, `result.json`,
# `config.json`, and `verifier/reward.json` where one exists. Only the
# documents -- the jobs themselves are 3.9 GB of agent transcripts and world
# trees, and none of that is what ingest reads.
#
# Real rather than synthetic on purpose. Every synthetic fixture in this file
# was written by someone who already knew what ingest expects, so it can only
# confirm agreement between two halves of one belief. These two directories
# were produced by Harbor and have already falsified one of those beliefs: five
# of `harbor_job_partial`'s eight trials carry a `result.json` that is not
# valid JSON (see `test_a_damaged_result_document_...`).
#
#   harbor_job_complete  <- 2026-08-17__16-58-54, 8 trials, all 8 readable
#   harbor_job_partial   <- 2026-08-17__16-21-14, 8 trial dirs, 3 with no
#                           result document and 5 with a damaged one

FIXTURES = Path(__file__).parent / "data"
COMPLETE_JOB = FIXTURES / "harbor_job_complete"
PARTIAL_JOB = FIXTURES / "harbor_job_partial"


def readable_trials(job_dir: Path) -> dict[str, dict]:
    """The trial documents on disk, parsed independently of the ingest code.

    Deliberately not `read_trial_results`: a test that asks the module under
    test what the file says can only prove the module agrees with itself.
    """
    trials = {}
    for result_path in sorted(job_dir.glob("*/result.json")):
        try:
            payload = json.loads(result_path.read_text())
        except json.JSONDecodeError:
            continue
        lock = json.loads((result_path.parent / "lock.json").read_text())
        payload["_lock_task_digest"] = (lock.get("task") or {})["digest"]
        trials[result_path.parent.name] = payload
    return trials


async def index_tasks_for(session, job_dir: Path) -> dict[str, UUID]:
    """A `tasks` row per digest the job's trial locks name.

    The join D11 exists for needs both sides present, and this half normally
    arrives from a corpus ingest of ~11 GB of bundles. Inserting the digests
    directly keeps these tests about the join rather than about the packer.
    """
    task_ids = {}
    for name, payload in readable_trials(job_dir).items():
        digest = payload["_lock_task_digest"]
        if digest in task_ids:
            continue
        task_name = payload.get("task_name") or name
        org, _, short = task_name.rpartition("/")
        task = Task(
            org=org or "apex-agents",
            name=short,
            digest=digest,
            archive_digest=digest,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            contributor_id=ADMIN.user_id,
            title=short,
            domain="fixture",
        )
        session.add(task)
        await session.flush()
        task_ids[digest] = task.task_id
    return task_ids


async def test_complete_corpus_job_preserves_evidence_and_reingests_without_duplicates(
    session, users, bundle_storage
) -> None:
    task_ids = await index_tasks_for(session, COMPLETE_JOB)
    assert len(task_ids) == 8
    report = await ingest_job(session, bundle_storage, ADMIN, COMPLETE_JOB)

    assert report.ingested == 8
    trials = (await session.scalars(sa.select(Trial))).all()

    on_disk = readable_trials(COMPLETE_JOB)
    for trial in trials:
        expected = _scrubbed(on_disk[trial.trial_name], shape_scrub)
        expected["_ge_evidence_authority"] = "legacy_unverified"
        assert trial.harbor_payload == expected

    job_document = json.loads((COMPLETE_JOB / "result.json").read_text())
    job = await session.scalar(sa.select(Job))
    # `trial_results` is the one documented omission: those became rows, and
    # duplicating them here would make the column enormous for no query.
    assert job.harbor_payload == _scrubbed(
        {k: v for k, v in job_document.items() if k != "trial_results"}, shape_scrub
    )

    for trial in trials:
        payload = on_disk[trial.trial_name]
        agent = payload["agent_info"]
        context = payload["agent_result"]

        assert str(trial.trial_id) == payload["id"]
        assert trial.task_digest == payload["_lock_task_digest"]
        assert trial.task_checksum == payload["task_checksum"]
        assert trial.task_name == payload["task_name"]
        assert trial.agent_name == agent["name"]
        assert trial.model_name == agent["model_info"]["name"]
        assert trial.model_provider == agent["model_info"]["provider"]
        assert trial.verifier_environment_mode == payload["verifier_environment_mode"]
        assert trial.n_input_tokens == context["n_input_tokens"]
        assert trial.n_cache_tokens == context["n_cache_tokens"]
        assert trial.n_output_tokens == context["n_output_tokens"]
        assert trial.cost_usd == pytest.approx(context["cost_usd"])

    expected = {
        (payload["id"], dimension): value
        for payload in on_disk.values()
        for dimension, value in payload["verifier_result"]["rewards"].items()
    }
    assert len(expected) == 16
    assert report.rewards_written == 16

    rows = (await session.scalars(sa.select(TrialReward))).all()
    assert len(rows) == 16
    assert {
        (str(row.trial_id), row.dimension): row.value for row in rows
    } == pytest.approx(expected)

    assert report.tasks_resolved == 8
    for trial in trials:
        assert trial.task_id == task_ids[trial.task_digest]

    costed = [t for t in trials if t.cost_usd is not None]
    assert len(costed) == 8

    rows = (await session.scalars(sa.select(CostAttribution))).all()
    assert {r.trial_id for r in rows} == {t.trial_id for t in costed}
    for row in rows:
        assert row.credential_source is CredentialSource.UNKNOWN
        assert row.cost_usd == pytest.approx(
            next(t.cost_usd for t in costed if t.trial_id == row.trial_id)
        )

    assert rows
    assert not any(row.delivery_eligible for row in rows)

    ineligible = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CostAttribution)
        .where(
            CostAttribution.credential_source.not_in(
                DELIVERY_ELIGIBLE_CREDENTIAL_SOURCES
            )
        )
    )
    assert ineligible == len(rows)

    async def counts() -> tuple[int, int, int, int]:
        return tuple(
            [
                await session.scalar(sa.select(sa.func.count()).select_from(table))
                for table in (Job, Trial, TrialReward, CostAttribution)
            ]
        )

    before = await counts()
    second = await ingest_job(session, bundle_storage, ADMIN, COMPLETE_JOB)

    assert second.ingested == 0
    assert second.already_indexed == 8
    assert await counts() == before


# --- the tolerant paths ----------------------------------------------------


async def test_partial_corpus_job_distinguishes_incomplete_and_unreadable_without_rows(
    session, users, bundle_storage
) -> None:
    """Incomplete and unreadable trial documents never mint database rows."""
    report = await ingest_job(session, bundle_storage, ADMIN, PARTIAL_JOB)

    incomplete = [o for o in report.outcomes if o.status == "incomplete"]
    assert len(incomplete) == 3
    assert {o.detail for o in incomplete} == {"no result.json (trial did not finish)"}
    assert {o.trial_name for o in incomplete} == {
        "world226-rm-07__TFJzSLH",
        "world425-jcf-01__GU2yrtD",
        "world425-tas-02__pRpxmNx",
    }
    assert all(o.trial_id is None for o in incomplete)
    # Eight trial directories, zero usable documents, zero rows.
    assert report.trial_dirs == 8
    assert report.ingested == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 0

    unreadable = [o for o in report.outcomes if o.status == "unreadable"]
    assert len(unreadable) == 5
    assert {o.detail for o in unreadable} == {"result.json present but unparseable"}
    assert report.incomplete == 3


async def test_a_graded_trial_with_no_result_is_incomplete_and_says_so(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Grading finishing after the job snapshot is the confusing case.

    A `verifier/reward.json` beside no `result.json` looks like a finished
    trial to anyone reading the directory, and is not one: the reward exists,
    the document that carries Harbor's trial id does not. The distinct message
    is the whole point -- "no result.json (trial did not finish)" would send an
    operator looking for a crash that never happened.

    Built from a real trial by removing its result document rather than
    captured, because Harbor produced no instance of this ordering in any of
    the 22 job directories on disk. The inputs are still real; only their
    combination is arranged.
    """
    job_dir = tmp_path / "graded"
    shutil.copytree(COMPLETE_JOB, job_dir)
    graded = job_dir / "world131-ib-05__TQwQvUh"
    assert (graded / "verifier" / "reward.json").is_file()
    (graded / "result.json").unlink()

    report = await ingest_job(session, bundle_storage, ADMIN, job_dir)

    outcome = next(o for o in report.outcomes if o.trial_name == graded.name)
    assert outcome.status == "incomplete"
    assert outcome.detail == "graded but no result.json yet"
    assert outcome.trial_id is None
    # The other seven still land: one trial's partial state is not the job's.
    assert report.ingested == 7
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 7
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.trial_name == graded.name)
        )
        == 0
    )


# --- cost attribution and credential source (SPEC 5.3c, D14) ---------------


def _seal_cache_writes(
    trial_dir: Path,
    *,
    agent: str,
    write_key: str | None,
    written: int | None,
    n_input: int,
    n_cache: int,
    n_output: int,
) -> UUID:
    """Point one trial at a production sealed write total and matching token counts."""
    result_path = trial_dir / "result.json"
    document = json.loads(result_path.read_text())
    document["agent_info"]["name"] = agent
    document["agent_result"] = {
        "n_input_tokens": n_input,
        "n_cache_tokens": n_cache,
        "n_output_tokens": n_output,
        "cost_usd": 0.35,
    }
    result_path.write_text(json.dumps(document))
    extra = (
        {write_key: written} if write_key is not None and written is not None else {}
    )
    trajectory = {
        "schema_version": "ATIF-v1.8",
        "agent": {"name": agent, "version": "1.0.0"},
        "steps": [],
        "final_metrics": {
            "total_prompt_tokens": n_input,
            "total_cached_tokens": n_cache,
            "total_completion_tokens": n_output,
            **({"extra": extra} if extra else {}),
        },
    }
    agent_dir = trial_dir / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "trajectory.json").write_text(json.dumps(trajectory))
    return UUID(document["id"])


async def _cost_writes(session, trial_id: UUID) -> int | None:
    """The cost row's cache-write count, or None when the column was not set."""
    row = await session.get(CostAttribution, trial_id)
    assert row is not None
    return row.n_cache_write_tokens


async def test_ingest_records_cache_write_tokens_from_claude_code_retained_metrics(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Claude Code's sealed creation total is stored, and a replay keeps it."""
    job_dir = write_job(tmp_path / "claude")
    trial_dir = write_trial(
        job_dir,
        trial_name="claude__t",
        task_name="claude",
        task_digest="sha256:" + "c" * 64,
    )
    trial_id = _seal_cache_writes(
        trial_dir,
        agent="claude-code",
        write_key="total_cache_creation_input_tokens",
        written=1500,
        n_input=5000,
        n_cache=3000,
        n_output=40,
    )

    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _cost_writes(session, trial_id) == 1500

    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _cost_writes(session, trial_id) == 1500


async def test_ingest_records_cache_write_tokens_from_codex_retained_metrics(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Codex's sealed write total lands on the cost row, and a replay keeps it."""
    job_dir = write_job(tmp_path / "codex")
    trial_dir = write_trial(
        job_dir,
        trial_name="codex__t",
        task_name="codex",
        task_digest="sha256:" + "d" * 64,
    )
    trial_id = _seal_cache_writes(
        trial_dir,
        agent="codex",
        write_key="total_cache_write_input_tokens",
        written=800,
        n_input=2000,
        n_cache=500,
        n_output=40,
    )

    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _cost_writes(session, trial_id) == 800

    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _cost_writes(session, trial_id) == 800


async def test_ingest_leaves_cache_write_tokens_null_when_a_trajectory_reports_none(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A trajectory with no write total leaves the cost column null, not zero."""
    job_dir = write_job(tmp_path / "silent")
    trial_dir = write_trial(
        job_dir,
        trial_name="silent__t",
        task_name="silent",
        task_digest="sha256:" + "e" * 64,
    )
    trial_id = _seal_cache_writes(
        trial_dir,
        agent="claude-code",
        write_key=None,
        written=None,
        n_input=5000,
        n_cache=3000,
        n_output=40,
    )

    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert await _cost_writes(session, trial_id) is None


async def test_ingest_drops_a_write_total_that_exceeds_the_input(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Reads plus writes past the input are not stored, and not stored as zero."""
    job_dir = write_job(tmp_path / "over")
    trial_dir = write_trial(
        job_dir,
        trial_name="over__t",
        task_name="over",
        task_digest="sha256:" + "f" * 64,
    )
    trial_id = _seal_cache_writes(
        trial_dir,
        agent="codex",
        write_key="total_cache_write_input_tokens",
        written=2500,
        n_input=5000,
        n_cache=3000,
        n_output=40,
    )

    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert await _cost_writes(session, trial_id) is None


async def test_ingest_does_not_clobber_a_reconcile_written_value_when_the_total_is_unknown(  # noqa: E501
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """An unknown replay leaves a cache-write count the reconcile already stored."""
    job_dir = write_job(tmp_path / "kept")
    trial_dir = write_trial(
        job_dir,
        trial_name="kept__t",
        task_name="kept",
        task_digest="sha256:" + "a" * 64,
    )
    trial_id = _seal_cache_writes(
        trial_dir,
        agent="claude-code",
        write_key=None,
        written=None,
        n_input=5000,
        n_cache=3000,
        n_output=40,
    )
    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    attribution = await session.get(CostAttribution, trial_id)
    assert attribution is not None
    assert attribution.n_cache_write_tokens is None
    attribution.n_cache_write_tokens = 42
    await session.commit()

    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    await session.refresh(attribution)
    assert attribution.n_cache_write_tokens == 42


def _direct_port_counts(trial_dir: Path, served_by_calls: dict[str, int]) -> None:
    """Make one trial a direct-lane port's result whose metadata counts providers."""
    result_path = trial_dir / "result.json"
    document = json.loads(result_path.read_text())
    document["agent_info"] = {
        "name": "atlas",
        "version": "1.0.0",
        "model_info": {"name": "deepseek/deepseek-v4-flash", "provider": "openrouter"},
    }
    # `Usage.populate_context` writes this key beside the port's own metadata.
    document["agent_result"]["metadata"] = {
        "port_identity": "atlas-direct-harbor",
        "served_by_calls": served_by_calls,
    }
    result_path.write_text(json.dumps(document))


def _multi_step_counts(trial_dir: Path, steps: list[dict[str, int] | None]) -> None:
    """Reshape a direct port's result as Harbor writes a multi-step trial: each step
    that ran an agent keeps its own context, and `None` marks a skipped step."""
    _direct_port_counts(trial_dir, {})
    result_path = trial_dir / "result.json"
    document = json.loads(result_path.read_text())
    context = document["agent_result"]
    document["agent_result"] = None
    document["step_results"] = [
        {
            "step_name": f"step_{index}",
            "agent_skipped": counts is None,
            "agent_result": None
            if counts is None
            else {
                **context,
                "metadata": {**context["metadata"], "served_by_calls": counts},
            },
        }
        for index, counts in enumerate(steps)
    ]
    result_path.write_text(json.dumps(document))


async def _serving_rows(session) -> list[tuple[object, ...]]:
    """Every serving-provider row as (model, provider, calls, prompt tokens)."""
    rows = await session.execute(
        sa.select(
            JobServingProvider.model,
            JobServingProvider.provider,
            JobServingProvider.calls,
            JobServingProvider.prompt_tokens,
        )
        .order_by(JobServingProvider.provider)
        .execution_options(populate_existing=True)
    )
    return [tuple(row) for row in rows]


async def test_ingest_records_served_by_calls_from_a_direct_port(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A direct port's per-provider counts land as calls-only rows for its job."""
    job_dir = write_job(tmp_path / "direct")
    trial_dir = write_trial(
        job_dir,
        trial_name="atlas__a",
        task_name="atlas",
        task_digest="sha256:" + "e" * 64,
    )
    _direct_port_counts(trial_dir, {"Wafer": 2, "DeepInfra": 1})

    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    model = "openrouter/deepseek/deepseek-v4-flash"
    assert await _serving_rows(session) == [
        (model, "DeepInfra", 1, None),
        (model, "Wafer", 2, None),
    ]


async def test_ingest_replay_does_not_double_count_serving_providers(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A replay writes the same totals; a trial that lands later is added once."""
    job_dir = write_job(tmp_path / "replay", finished=False, n_running=1)
    first = write_trial(
        job_dir,
        trial_name="atlas__a",
        task_name="atlas",
        task_digest="sha256:" + "e" * 64,
    )
    _direct_port_counts(first, {"Wafer": 2})
    model = "openrouter/deepseek/deepseek-v4-flash"

    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _serving_rows(session) == [(model, "Wafer", 2, None)]

    later = write_trial(
        job_dir,
        trial_name="atlas__b",
        task_name="atlas",
        task_digest="sha256:" + "e" * 64,
    )
    _direct_port_counts(later, {"Wafer": 3})
    write_job(job_dir, finished=True, n_running=0)
    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    assert await _serving_rows(session) == [(model, "Wafer", 5, None)]


async def test_ingest_records_each_agent_steps_counts_of_a_multi_step_trial(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A multi-step trial counts on its steps' contexts; a skipped step adds none."""
    job_dir = write_job(tmp_path / "steps")
    trial_dir = write_trial(
        job_dir,
        trial_name="atlas__a",
        task_name="atlas",
        task_digest="sha256:" + "e" * 64,
    )
    _multi_step_counts(trial_dir, [{"Wafer": 2}, None, {"Wafer": 1, "DeepInfra": 3}])

    await ingest_job(session, bundle_storage, ADMIN, job_dir)

    model = "openrouter/deepseek/deepseek-v4-flash"
    assert await _serving_rows(session) == [
        (model, "DeepInfra", 3, None),
        (model, "Wafer", 3, None),
    ]


async def test_a_receiptless_reimport_with_changed_counts_keeps_only_the_new_set(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A re-import that replaces a trial's counts drops providers it no longer names."""
    job_dir = write_job(tmp_path / "changed")
    trial_dir = write_trial(
        job_dir,
        trial_name="atlas__a",
        task_name="atlas",
        task_digest="sha256:" + "e" * 64,
    )
    model = "openrouter/deepseek/deepseek-v4-flash"
    _direct_port_counts(trial_dir, {"Wafer": 2})
    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _serving_rows(session) == [(model, "Wafer", 2, None)]

    _direct_port_counts(trial_dir, {"DeepInfra": 2})
    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _serving_rows(session) == [(model, "DeepInfra", 2, None)]

    _direct_port_counts(trial_dir, {})
    await ingest_job(session, bundle_storage, ADMIN, job_dir)
    assert await _serving_rows(session) == []
