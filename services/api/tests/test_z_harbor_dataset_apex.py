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
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import tomllib
from pathlib import Path
from typing import Any

import pytest
import rfc8785

from ge_api.services.harbor_dataset_curate import MANIFEST_NAME, digest_bytes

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
