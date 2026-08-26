"""Ticket 116 M4: the whole APEX corpus, as one curated envelope.

The frozen sample (`test_harbor_dataset_sample.py`) asks whether twenty chosen
members still behave the way they were recorded behaving. This asks the one
question a twenty-item sample cannot: does the design hold when all 480 members
are in one envelope at once. Two things only appear at that size -- whether
every member converts rather than most of them, and whether the sharing between
world copies is worth what the design claims it is worth.

**This suite reads the envelope, not the mount, for everything expensive.**
Curating 480 members is a 169.5 GB read over SMB and is emphatically not a
thing a test does; the envelope is built once by hand and the assertions here
are about the document and the objects it names. Two cheap tests do read the
mount, because "the corpus still declares 480 members" is the only claim whose
subject is the corpus rather than the envelope, and a curated envelope cannot
notice its source moving underneath it.

A missing envelope **fails** rather than skips, and the failure carries the
command that builds one. A suite that quietly no-ops when its input is absent
is a suite that has stopped answering the question it was written for. The one
thing that does skip is an unset `P116_APEX_ENVELOPE` — that is not "the
envelope is gone", it is "nobody told this machine where to look", and the two
deserve different answers.

The last section asks a different question of the same corpus, and reads
neither the mount nor the envelope to ask it: given only what was published --
a row in Postgres and a bucket of content-addressed objects -- does a member
come back byte-for-byte? That is the claim the whole design rests on, and it is
the one thing an envelope on the same disk as its source cannot demonstrate.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
import rfc8785
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from ge_api.services.bundles import harbor_content_digest
from ge_api.services.harbor_dataset_curate import MANIFEST_NAME, digest_bytes
from ge_core.adapters.factory import build_object_storage
from ge_core.config import Settings, StorageBackend
from ge_core.layer_manifest import decode_layer_manifest, tree_entries, tree_resources
from ge_core.ports.storage import ObjectStorage

pytestmark = pytest.mark.apex

#: The read-only export, shared with the frozen sample so one machine setting
#: moves both suites.
HARBOR_DATASETS = Path(
    os.environ.get("P116_HARBOR_DATASETS", "/Volumes/datasets/harbor-datasets")
)

APEX_SOURCE = HARBOR_DATASETS / "apex-agents"

#: The envelope Task 6 built, on local disk. Never under `/Volumes`: the mount
#: is read-only and is the input.
#:
#: Required rather than defaulted. It used to carry one machine's home
#: directory as its fallback, which put a principal's path in the repository
#: and quietly made "the envelope is missing" indistinguishable from "you are
#: not the machine that built it". Absent, the envelope tests skip with the
#: variable named; the `apex` marker is what keeps this suite out of CI, so a
#: skip here is a machine that has not been told where to look, not a silent
#: no-op in the gate.
APEX_ENVELOPE = (
    Path(os.environ["P116_APEX_ENVELOPE"])
    if os.environ.get("P116_APEX_ENVELOPE")
    else None
)

#: What the corpus was measured at before this milestone planned anything
#: against it. A disagreement is corpus drift, and the point of asserting it is
#: that every other number here is derived from a walk of these members.
EXPECTED_MEMBERS = 480

#: How many stored objects get rehashed. Reading all of them back is 11.8 GB of
#: local IO for a property the content-addressing already makes true by
#: construction; a fixed seed over a fixed manifest is the same twenty-five
#: objects on every run, which is what makes a failure reproducible rather than
#: a thing that happened once.
REHASH_SAMPLE = 25
REHASH_SEED = 116


def _envelope() -> Path:
    """The envelope root, or a skip naming the variable that would supply it."""
    if APEX_ENVELOPE is None:
        pytest.skip(
            "set P116_APEX_ENVELOPE to the full-corpus envelope built by "
            "`ge-ingest dataset-curate <corpus> --out <dir>`"
        )
    return APEX_ENVELOPE


def _build_command() -> str:
    return (
        "uv run ge-ingest dataset-curate "
        f"{APEX_SOURCE} --out $P116_APEX_ENVELOPE "
        "--metrics-json /tmp/p116-m4-apex-metrics.json"
    )


@pytest.fixture(scope="session")
def apex_manifest() -> dict[str, Any]:
    """The full-corpus manifest, or a failure naming the command that makes one.

    Missing envelope is a *failure*, not a skip: the suite exists to notice
    that. Only an unset `P116_APEX_ENVELOPE` skips, because that means nobody
    told this machine where to look.
    """
    path = _envelope() / MANIFEST_NAME
    if not path.is_file():
        pytest.fail(
            f"no full-corpus envelope at {path.parent}. Build one with:\n"
            f"  {_build_command()}"
        )
    return json.loads(path.read_bytes())


def _object_path(digest: str) -> Path:
    hexdigest = digest.removeprefix("sha256:")
    root = _envelope()
    return root / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest


# ---------------------------------------------------------------------------
# The corpus itself


def _declared_members() -> list[str]:
    """Every member's directory name, in the descriptor's own order.

    `[[tasks]] name` is `org/task-id` and the tree beside it is named for the
    half after the slash -- which is the disagreement that makes `handbook`
    refuse in the frozen sample, so it is read here rather than assumed.
    """
    descriptor = tomllib.loads(
        (APEX_SOURCE / "tasks" / "dataset.toml").read_text(encoding="utf-8")
    )
    return [entry["name"].split("/", 1)[1] for entry in descriptor["tasks"]]


def test_the_corpus_still_declares_four_hundred_and_eighty_members() -> None:
    """`tasks/dataset.toml` is what fixes ordinal order, so it is what drifts."""
    assert len(_declared_members()) == EXPECTED_MEMBERS


def test_every_declared_member_has_a_tree_on_the_mount() -> None:
    """A descriptor entry with no directory is the `handbook` failure mode.

    The frozen sample carries one member that refuses for exactly this reason.
    Asserting it corpus-wide is what says the 480 in the envelope came from 480
    trees rather than from 480 lines of TOML.
    """
    missing = [
        name
        for name in _declared_members()
        if not (APEX_SOURCE / "tasks" / name).is_dir()
    ]
    assert missing == []


# ---------------------------------------------------------------------------
# The envelope


def test_the_envelope_carries_every_member_and_refuses_none(
    apex_manifest: dict[str, Any],
) -> None:
    """480 converted, nothing dropped, ordinals contiguous from zero.

    Carried from the Task 4 review: a run in which every member fails still
    exits 0, so the count and the failure list are the verdict and the exit
    code is not.
    """
    tasks = apex_manifest["tasks"]

    assert apex_manifest["conversion_failures"] == []
    assert len(tasks) == EXPECTED_MEMBERS
    assert [task["ordinal"] for task in tasks] == list(range(EXPECTED_MEMBERS))
    assert {task["conversion"]["status"] for task in tasks} == {"converted"}
    assert len({task["source_task_id"] for task in tasks}) == EXPECTED_MEMBERS


def test_the_manifest_is_canonical_bytes_and_digests_to_itself(
    apex_manifest: dict[str, Any],
) -> None:
    """The identity every downstream row is keyed on, re-derived off disk.

    `--expected-digest` is taken over these exact bytes, so RFC 8785 plus one
    trailing newline is not a formatting preference: reflow the JSON or drop
    the LF and every receipt downstream of it moves. Re-encoding the parsed
    document and comparing is what notices, and at 480 members with tens of
    thousands of object records it is the size where a serializer that sorts
    or escapes differently would first show up.

    `apex_manifest` supplies the parsed document; the comparison is against the
    file's own bytes, because the claim is about the bytes and not about
    anything a JSON decode preserved.
    """
    raw = (_envelope() / MANIFEST_NAME).read_bytes()

    assert raw.endswith(b"\n")
    assert raw == rfc8785.dumps(apex_manifest) + b"\n"
    assert digest_bytes(raw) == f"sha256:{hashlib.sha256(raw).hexdigest()}"


def test_the_manifest_declares_no_apps(apex_manifest: dict[str, Any]) -> None:
    """Harbor's own descriptors are the only descriptors (`ebfbf58`).

    An MCP server is not a thing Harbor has a concept of, so the 11 servers
    this corpus ships travel as the bytes inside the task trees that carry
    them. At 480 members and 4,376 declarations that is the ruling's widest
    test: nothing in the corpus can talk the curator back into an app record.
    """
    assert apex_manifest["apps"] == []
    assert {tuple(task["app_identities"]) for task in apex_manifest["tasks"]} == {()}


def test_every_object_the_manifest_names_is_on_disk_at_its_declared_size(
    apex_manifest: dict[str, Any],
) -> None:
    """A stat per object -- the cheap half of "the envelope is complete"."""
    wrong: list[str] = []
    for record in apex_manifest["objects"]:
        path = _object_path(record["digest"])
        if not path.is_file():
            wrong.append(f"{record['digest']} missing")
        elif path.stat().st_size != record["size_bytes"]:
            wrong.append(
                f"{record['digest']} is {path.stat().st_size} bytes, "
                f"declared {record['size_bytes']}"
            )
    assert wrong == []


def test_a_seeded_sample_of_stored_objects_hashes_to_its_own_name(
    apex_manifest: dict[str, Any],
) -> None:
    """The expensive half, on a fixed sample: the store is content-addressed."""
    digests = sorted(record["digest"] for record in apex_manifest["objects"])
    chosen = random.Random(REHASH_SEED).sample(
        digests, min(REHASH_SAMPLE, len(digests))
    )
    wrong = []
    for digest in chosen:
        hasher = hashlib.sha256()
        with _object_path(digest).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
        if f"sha256:{hasher.hexdigest()}" != digest:
            wrong.append(digest)
    assert wrong == []


def test_every_task_tree_named_by_the_manifest_was_emitted(
    apex_manifest: dict[str, Any],
) -> None:
    """`bundle_path` is what the importer opens; 480 of them have to be there."""
    absent = [
        task["bundle_path"]
        for task in apex_manifest["tasks"]
        if not (_envelope() / task["bundle_path"]).is_dir()
    ]
    assert absent == []


def test_every_member_records_its_declared_digest_as_stale(
    apex_manifest: dict[str, Any],
) -> None:
    """The M4 ruling, at the size that made it a ruling.

    `tasks/dataset.toml` declares a content digest per member and every one of
    them disagrees with the tree beside it, because the worlds are unpacked
    into `environment/` after `harbor add` wrote those digests. The computed
    digest is authoritative and the disagreement travels as evidence: refusing
    on it would refuse all 480 members over stale metadata, and publishing the
    declared value would hand the importer a digest it re-derives and rejects.

    Read out of the stored evidence objects rather than off the task records,
    which is where the curator writes the verdict -- so this notices both a
    corpus refresh that fixes the descriptors and a curator that quietly stops
    recording the check.
    """
    verdicts: dict[str, int] = {}
    for task in apex_manifest["tasks"]:
        evidence = json.loads(
            _object_path(task["validation"]["evidence_digest"]).read_bytes()
        )
        assert evidence["source_task_id"] == task["source_task_id"]
        assert evidence["bundle_digest"] == task["bundle_digest"]
        for check in evidence["checks"]:
            verdicts[check] = verdicts.get(check, 0) + 1

    assert verdicts.get("declared_digest_stale") == EXPECTED_MEMBERS
    assert "declared_digest_matches_tree" not in verdicts


def test_sharing_between_worlds_is_what_makes_the_corpus_storable(
    apex_manifest: dict[str, Any],
) -> None:
    """The design claim, measured on the whole corpus rather than extrapolated.

    33 worlds carry 480 tasks, so effectively every byte of a bundle is world
    content it shares with hundreds of its siblings. A 30-task extrapolation of
    this ratio was wrong by 2.4x, which is the reason the assertion is a floor
    on the full run and not an equality against a remembered number: what has
    to hold is that the sharing exists and is worth an order of magnitude, and
    a corpus refresh that adds a world should not turn this red.
    """
    logical = sum(task["resources"]["logical_bytes"] for task in apex_manifest["tasks"])
    stored = sum(record["size_bytes"] for record in apex_manifest["objects"])

    assert logical > 100 * 1024**3
    assert stored < 20 * 1024**3
    assert logical / stored >= 10


# ---------------------------------------------------------------------------
# Spot fidelity: five members rebuilt from the published store alone

#: The publication Task 6 made. Nothing below reads `APEX_ENVELOPE` or the
#: mount: the manifest is fetched from CAS by the digest the publication row
#: carries, so a member's declared shape and its bytes both arrive from the
#: place a consumer would get them rather than from the disk that made them.
APEX_DATABASE_URL = os.environ.get(
    "P116_APEX_DATABASE_URL",
    "postgresql+asyncpg://ge:ge@localhost:5432/ge_accept_p116_m4_t6_171809",
)

PUBLISHED_MANIFEST_DIGEST = os.environ.get(
    "P116_APEX_MANIFEST_DIGEST",
    "sha256:37fa11169d551c736f94f62433fdb991047877e80a6eb9bc0437888ee00370f7",
)

#: Six members across six worlds, chosen for what each one carries rather than
#: for being cheap, and spanning the corpus from 15.7 MB to 2.12 GB. The value
#: is the MCP server count, asserted against the rebuilt `task.toml` because
#: MCP declarations are what the M3 ruling makes travel as bytes rather than as
#: catalog rows -- and a round trip that dropped them would still hash to the
#: same tree digest for every member that declares none. Every member of this
#: corpus declares 9 or 11, so 11 is the widest there is.
SPOT_MEMBERS: dict[str, int] = {
    # 2,117,269,053 B. The multi-gigabyte member the milestone had never
    # actually materialised -- a 2 GB claim with a measurement behind it.
    # Task 6's amendment reported this member as nonexistent, having read the
    # figure as a file size; it is a *member* size and 16 members exceed 2 GB.
    "world-221-hy-05": 9,
    # Holds the corpus's largest file, 181,664,922 B (Task 6 §5.2), and is one
    # of the 19 members sharing it.
    "world-246-il-01": 11,
    # One of the 37 members macOS SMB could not open at all: its own directory
    # is where the NFD names that refused the first curate live.
    "law-world-423-dm-03": 9,
    # 562 MB over 136 files, and the corpus's third-largest single file at
    # 168,761,054 B.
    "128-jr-1": 9,
    # 15.7 MB, rank 12 of 480 -- the small end of the range. Not the smallest,
    # which is `world425-avk-01` at 14,329,649 B.
    "world425-amk-01": 9,
    # 217.7 MB, rank 250 of 480: the median member by logical bytes.
    "w127-ah-task-3": 9,
}


def _published_storage() -> ObjectStorage:
    """The configured backend, through the one module allowed to name adapters.

    Built from `Settings` rather than by constructing `GcsStorage` directly:
    a test that names the adapter has hard-coded the backend and would keep
    passing against local disk, which is the one thing this section must not
    be able to do.
    """
    settings = Settings()
    if settings.storage.backend is not StorageBackend.GCS:
        pytest.fail(
            "spot fidelity reads the published store. Set GE_STORAGE__BACKEND=gcs "
            "with GE_STORAGE__BUCKET, GE_STORAGE__PROJECT and "
            f"GE_STORAGE__SIGNING_SERVICE_ACCOUNT (backend is "
            f"{settings.storage.backend.value})"
        )
    return build_object_storage(settings)


async def _canonical_rows() -> dict[str, tuple[str, str]]:
    """`source_task_id -> (task_digest, bundle_manifest_digest)`, from Postgres.

    Read over the raw tables rather than through a service, because the claim
    is about what was persisted: a projection that recomputed either digest on
    the way out would make the comparison below vacuous.

    The single-publication assertion is a drift guard, not housekeeping. The
    manifest is fetched by `PUBLISHED_MANIFEST_DIGEST` while the rows are
    fetched by `source_task_id`, so if this database ever held a second
    publication the two halves could describe different datasets and still
    agree with themselves. Pinning the database to exactly the publication the
    digest names is what keeps the comparison honest.
    """
    engine = create_async_engine(APEX_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            published = (
                (
                    await connection.execute(
                        text(
                            "select manifest_digest from canonical_dataset_publications"
                        )
                    )
                )
                .scalars()
                .all()
            )
            rows = (
                await connection.execute(
                    text(
                        "select source_task_id, task_digest, bundle_manifest_digest "
                        "from canonical_dataset_tasks "
                        "where source_task_id = any(:members)"
                    ),
                    {"members": list(SPOT_MEMBERS)},
                )
            ).all()
    finally:
        await engine.dispose()

    assert list(published) == [PUBLISHED_MANIFEST_DIGEST]
    return {row[0]: (row[1], row[2]) for row in rows}


def _mcp_declarations(tree: Path) -> int:
    """How many MCP servers the rebuilt descriptor declares."""
    descriptor = tomllib.loads((tree / "task.toml").read_text(encoding="utf-8"))
    return len(descriptor.get("environment", {}).get("mcp_servers", []))


async def test_six_members_rebuild_from_the_published_store_at_their_row_digests(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The whole design, end to end, on six members and nothing local.

    Each member is materialised into a fresh empty directory from the layer
    manifest its own canonical row names, and the rebuilt tree is then measured
    three ways against things written before it existed: Harbor's content
    digest against the row's `task_digest`, the resource envelope against the
    manifest's `resources`, and the MCP count against the descriptor. Digest
    equality alone would not catch a tree that came back complete but wrong in
    a file Harbor does not hash, which is why the byte counts are compared too.

    `tree_entries`/`tree_resources` are the same functions that produced the
    manifest's numbers, so the comparison is against that definition of the
    resource envelope rather than against a second one written here.
    """
    storage = _published_storage()
    rows = await _canonical_rows()
    assert sorted(rows) == sorted(SPOT_MEMBERS)

    manifest = json.loads(await storage.get_bytes(PUBLISHED_MANIFEST_DIGEST))
    declared = {task["source_task_id"]: task for task in manifest["tasks"]}

    observed: dict[str, dict[str, object]] = {}
    expected: dict[str, dict[str, object]] = {}
    ledger: list[str] = []
    for member, mcp_servers in SPOT_MEMBERS.items():
        task_digest, layer_digest = rows[member]
        record = declared[member]
        assert (task_digest, layer_digest) == (
            record["bundle_digest"],
            record["bundle_manifest_digest"],
        )
        entries = decode_layer_manifest(await storage.get_bytes(layer_digest))
        fetched = sum(entry.size or 0 for entry in entries)

        with tempfile.TemporaryDirectory() as raw:
            tree = Path(raw) / member
            started = time.monotonic()
            await storage.materialise_dir(layer_digest, tree)
            elapsed = time.monotonic() - started

            observed[member] = {
                "harbor_digest": harbor_content_digest(tree),
                "mcp_servers": _mcp_declarations(tree),
                **tree_resources(tree_entries(tree)),
            }

        expected[member] = {
            "harbor_digest": task_digest,
            "mcp_servers": mcp_servers,
            **record["resources"],
        }
        ledger.append(
            f"{member}: {observed[member]['harbor_digest']} "
            f"== row {task_digest} | fetched {fetched} B in {elapsed:.1f}s "
            f"({fetched / elapsed / 1e6:.1f} MB/s)"
        )

    with capsys.disabled():
        print("\n" + "\n".join(ledger))
    assert observed == expected
