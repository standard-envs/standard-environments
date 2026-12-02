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
















# ---------------------------------------------------------------------------
# idempotence and resumability
# ---------------------------------------------------------------------------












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












# ---------------------------------------------------------------------------
# job and trial ingest (category A)
# ---------------------------------------------------------------------------






















# ---------------------------------------------------------------------------
# partial output -- the real corpus has this, so the ingest must survive it
# ---------------------------------------------------------------------------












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




















# ---------------------------------------------------------------------------
# digest drift -- the manifest going stale under a live corpus
# ---------------------------------------------------------------------------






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










# ---------------------------------------------------------------------------
# the package beside the bundles (ticket 006 amendment)
# ---------------------------------------------------------------------------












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




# --- the tolerant paths ----------------------------------------------------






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








