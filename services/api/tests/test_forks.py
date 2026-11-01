"""Forking an indexed task (SPEC 8.4g, ticket 008; first used by 015).

008 added `tasks.forked_from_digest` and the trigger that privatises anything
carrying one. These are the tests that the *write* path honours what the column
promised: a fork is its own identity, it points at the version it came from, it
is private whatever the parent was, and it does not quietly become more
commercially eligible than its parent.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.services.bundles import TaskIdentityInAuthoring, ingest_bundle
from ge_api.services.forks import ForkRefused, fork_task, rewrite_task_name
from ge_api.testing import write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def test_rewrite_renames_the_task_and_nothing_else(tmp_path: Path) -> None:
    """`name` is not unique in a task.toml -- every MCP server has one."""
    root = write_bundle(tmp_path / "bundle")
    rewrite_task_name(root / "task.toml", "acme/widget-fork")

    text = (root / "task.toml").read_text()
    assert 'name = "acme/widget-fork"' in text
    assert 'name = "sheets"' in text, "renamed an MCP server instead of the task"


def test_rewrite_preserves_comments(tmp_path: Path) -> None:
    """The corpus's comments carry gotchas; a TOML round-trip would drop them.

    Also the reason the fork's digest differs from its parent's in exactly one
    file rather than everywhere.
    """
    root = write_bundle(tmp_path / "bundle")
    before = (root / "task.toml").read_text().splitlines()
    rewrite_task_name(root / "task.toml", "acme/widget-fork")
    after = (root / "task.toml").read_text().splitlines()

    assert len(before) == len(after)
    assert sum(a != b for a, b in zip(before, after, strict=True)) == 1


def test_rewrite_refuses_a_task_toml_with_no_name(tmp_path: Path) -> None:
    task_toml = tmp_path / "task.toml"
    task_toml.write_text("[task]\ndescription = 'nameless'\n")
    with pytest.raises(ForkRefused):
        rewrite_task_name(task_toml, "acme/widget-fork")


async def test_a_task_relying_on_repository_defaults_can_be_forked(
    session, users, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """A fork has no repository to inherit from, which refuses nothing here."""
    root = write_bundle(tmp_path / "bundle")
    with (root / "task.toml").open("a") as target:
        target.write("\n[metadata.ge]\nhuman_review_enabled = true\n")
    with monkeypatch.context() as imported:
        imported.setattr(
            "ge_api.services.bundles.validate_human_review_metadata",
            lambda *_args, **_kwargs: None,
        )
        parent = await ingest_bundle(session, bundle_storage, CONTRIBUTOR, root)
    forked = await fork_task(
        session, bundle_storage, CONTRIBUTOR, parent.task, name="widget-fork"
    )
    assert forked.task.forked_from_digest == parent.task.digest


async def test_a_fork_is_a_new_identity_pointing_at_its_parent(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        name="widget-fork",
    )

    assert result.created is True
    assert result.task.qualified_name == "acme/widget-fork"
    assert result.digest != parent.digest, "a fork must not collide with its parent"
    assert result.task.forked_from_digest == parent.digest
    assert result.task.declared_mcp_servers == parent.declared_mcp_servers
    assert result.task.declared_instruction_bytes is not None
    # Version numbering is per (org, name), so a fork starts its own history
    # rather than superseding the task it came from.
    assert result.task.version == 1
    await session.refresh(parent)
    assert parent.superseded_by_task_id is None


async def test_a_fork_of_a_public_task_is_private(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """R25/SPEC 8.4g: forking a public task must not republish it.

    The parent is made public by the route that actually produces public tasks
    -- `provenance = benchmark_reference`, which the INSERT trigger derives
    `benchmark` from -- rather than by an UPDATE to whatever
    `default_visibility_for_new_tasks` happens to return today. Written that way
    on purpose: today's default is already `benchmark`, so an UPDATE to
    `benchmark` is value-identical, the trigger short-circuits on
    `IS NOT DISTINCT FROM`, and the test would prove the fork is private while
    proving nothing about the parent. Deriving it from provenance keeps this
    testing the invariant after the P4 flip to `oidc`, when the default becomes
    private.
    """
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    await session.refresh(parent)
    assert parent.visibility is TaskVisibility.BENCHMARK
    assert parent.visibility.is_public

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        name="widget-fork",
    )

    assert result.task.visibility is TaskVisibility.PRIVATE


async def test_a_fork_inherits_provenance_rather_than_defaulting(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """SPEC 8.6: forking benchmark content must not make it listable."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    assert parent.provenance is TaskProvenance.BENCHMARK_REFERENCE

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        name="widget-fork",
    )

    assert result.task.provenance is TaskProvenance.BENCHMARK_REFERENCE


async def test_fork_of_accepted_benchmark_task_lands_draft(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork is a user's copy, so it lands draft even when its parent is accepted."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    await session.flush()

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        name="widget-fork",
    )

    assert result.task.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert result.task.state is ReviewState.DRAFT


async def test_a_fork_gets_its_own_ungated_gate_row(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The fork is a different task version, so nothing about the parent's gate
    result carries over -- it has to be gated on its own bytes."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == parent.task_id)
        .values(nop_reward=0.0, oracle_reward=1.0)
    )

    result = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        name="widget-fork",
    )

    gate = await session.get(ValidityGateResult, result.task.task_id)
    assert gate is not None
    assert gate.nop_reward is None
    assert gate.oracle_reward is None


async def test_forking_the_fork_chains_lineage(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    first = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        name="widget-fork",
    )
    second = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        first.task,
        name="widget-fork-2",
    )

    assert second.task.forked_from_digest == first.digest
    assert first.task.forked_from_digest == parent.digest


async def test_a_fork_cannot_reuse_the_parents_name(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Refused with a message rather than left to fail on the digest UNIQUE."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task

    with pytest.raises(ForkRefused):
        await fork_task(
            session,
            bundle_storage,
            CONTRIBUTOR,
            parent,
            name=parent.name,
        )


async def test_a_task_with_no_bytes_cannot_be_forked(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    parent.archive_digest = None
    await session.flush()

    with pytest.raises(ForkRefused):
        await fork_task(
            session,
            bundle_storage,
            CONTRIBUTOR,
            parent,
            name="widget-fork",
        )


# --- what the xhigh review found, each with the case that catches it ---------


def test_rewrite_recognises_a_header_with_a_trailing_comment(tmp_path: Path) -> None:
    """This corpus comments nearly every table; a header the tracker misses is
    worse than no tracker, because the stale section renames the next table's
    `name` instead."""
    root = write_bundle(tmp_path / "bundle")
    task_toml = root / "task.toml"
    task_toml.write_text(
        task_toml.read_text()
        .replace("[task]", "[task]  # the task table")
        .replace(
            "[[environment.mcp_servers]]",
            "[[environment.mcp_servers]]  # the sheets one",
        )
    )

    rewrite_task_name(task_toml, "acme/widget-fork")

    text = task_toml.read_text()
    assert 'name = "acme/widget-fork"' in text
    assert 'name = "sheets"' in text


def test_rewrite_renames_the_task_even_when_another_name_comes_first(
    tmp_path: Path,
) -> None:
    """The fixture happens to put `[task]` first, so the `not replaced` latch
    alone gives the right answer and section-awareness goes untested. This
    orders an MCP server ahead of `[task]`, which is the case that fails
    without it."""
    root = write_bundle(tmp_path / "bundle")
    task_toml = root / "task.toml"
    task_toml.write_text(
        '[[environment.mcp_servers]]\nname = "sheets"\ntransport = "stdio"\n'
        'command = "sheets-mcp"\n\n[task]\nname = "acme/widget"\n'
    )

    rewrite_task_name(task_toml, "acme/widget-fork")

    parsed = tomllib.loads(task_toml.read_text())
    assert parsed["task"]["name"] == "acme/widget-fork"
    assert parsed["environment"]["mcp_servers"][0]["name"] == "sheets"


def test_rewrite_refuses_when_the_name_it_edited_was_not_the_task_name(
    tmp_path: Path,
) -> None:
    """A line scanner cannot see TOML string state: a `name = "..."` line inside
    a multi-line string absorbs the rewrite and leaves the real `[task] name`
    alone. Parsing the result back is what turns that from a silent
    parent-identity collision into a refusal."""
    task_toml = tmp_path / "task.toml"
    task_toml.write_text(
        '[task]\nnotes = """\nname = "example/placeholder"\n"""\nname = "acme/widget"\n'
    )
    before = task_toml.read_bytes()

    with pytest.raises(ForkRefused):
        rewrite_task_name(task_toml, "acme/widget-fork")

    assert task_toml.read_bytes() == before, "a refused rewrite must not edit the file"


def test_rewrite_preserves_crlf_bytes(tmp_path: Path) -> None:
    """`read_text`/`write_text` translate line endings, so a CRLF bundle would
    come back LF -- every line changed, which is exactly what the regex instead
    of a TOML round-trip exists to avoid. Bytes in, bytes out."""
    task_toml = tmp_path / "task.toml"
    task_toml.write_bytes(
        b'# a comment\r\n[task]\r\nname = "acme/widget"\r\ndescription = "x"\r\n'
    )

    rewrite_task_name(task_toml, "acme/widget-fork")

    after = task_toml.read_bytes()
    assert after.count(b"\r\n") == 4
    assert after.replace(b"\r\n", b"").count(b"\n") == 0, "a lone LF was introduced"
    assert b'name = "acme/widget-fork"\r\n' in after


@pytest.mark.parametrize(
    "org,name",
    [
        ("acme", 'x"\ntitle = "PWNED'),  # closes the string, injects a key
        ("acme", ""),  # empty name indexes a row with no name
        ("acme", "   "),  # whitespace-only
        ("acme", ".."),  # path-traversal shape
        ("a/b", "widget-fork"),  # a slash in org re-splits the identity
        ("   ", "widget-fork"),  # whitespace-only org
    ],
)
async def test_a_fork_identity_is_validated_on_both_halves(
    session, users, bundle_storage, tmp_path: Path, org: str, name: str
) -> None:
    """`name` was checked and `org` was not, which is no check at all:
    `parse_bundle` splits on the first slash, so a slash in `org` lands the fork
    under an org and a name nobody asked for."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task

    with pytest.raises(ForkRefused):
        await fork_task(
            session,
            bundle_storage,
            CONTRIBUTOR,
            parent,
            name=name,
            org=org,
        )


async def test_a_fork_never_supersedes_a_task_that_already_holds_the_name(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Without this, the fork becomes version N+1 of the incumbent and stamps
    `superseded_by_task_id` on it -- and since the catalog filters on that
    column, the incumbent disappears for everyone while the private fork that
    replaced it is visible only to the forker."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    incumbent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "victim", name="victim-org/victim-task"),
            layered=True,
        )
    ).task

    with pytest.raises(ForkRefused):
        await fork_task(
            session,
            bundle_storage,
            CONTRIBUTOR,
            parent,
            name=incumbent.name,
            org=incumbent.org,
        )

    await session.refresh(incumbent)
    assert incumbent.superseded_by_task_id is None


async def test_locked_fork_ingest_rechecks_an_identity_won_after_preflight(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The ingest lock, not a stale fork preflight, arbitrates the identity."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    incumbent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "winner", name="winner/claimed"),
            layered=True,
        )
    ).task
    fork_bytes = write_bundle(tmp_path / "late-fork", name="winner/claimed")

    with pytest.raises(TaskIdentityInAuthoring):
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            fork_bytes,
            layered=True,
            forked_from_digest=parent.digest,
            provenance=parent.provenance,
        )

    await session.refresh(incumbent)
    assert incumbent.superseded_by_task_id is None


async def test_forking_the_same_task_twice_is_refused_not_silently_reused(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Fork bytes are a pure function of (parent bytes, qualified name), so a
    repeat reproduces the digest. `ingest_bundle` then returns the existing row
    *before* the INSERT that applies lineage, provenance and the privatising
    trigger — so without this guard the second caller receives the first
    caller's row and it is logged as a successful fork."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    first = await fork_task(
        session,
        bundle_storage,
        CONTRIBUTOR,
        parent,
        name="widget-fork",
    )
    # Free the name so the occupied-name guard is not what refuses the retry --
    # this test is about the digest collision underneath it.
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == first.task.task_id)
        .values(name="widget-fork-renamed")
    )

    with pytest.raises(ForkRefused):
        await fork_task(
            session,
            bundle_storage,
            CONTRIBUTOR,
            parent,
            name="widget-fork",
        )


async def test_a_fork_resolves_its_parents_registry_images(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Bindings are per task version; a fork without its parent's has no images."""
    from ge_api.db.tables import EnvironmentImage, TaskEnvironmentImage
    from ge_api.services.sandbox import registry_image_bindings
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    image = EnvironmentImage(
        reference="acme/widget-env:1",
        repository="us-docker.pkg.dev/ge/central/widget-env",
        registry_host="us-docker.pkg.dev",
        tag="1",
        resolved_digest="sha256:" + "f" * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.IMPORTED,
    )
    session.add(image)
    await session.flush()
    session.add(TaskEnvironmentImage(task_id=parent.task_id, image_id=image.image_id))
    await session.flush()

    fork = (
        await fork_task(
            session, bundle_storage, CONTRIBUTOR, parent, name="widget-images"
        )
    ).task

    mapping, missing, _ = await registry_image_bindings(
        session, ["acme/widget-env:1"], task_id=fork.task_id
    )
    assert missing == []
    assert mapping == {
        "acme/widget-env:1": "us-docker.pkg.dev/ge/central/widget-env@sha256:"
        + "f" * 64
    }
