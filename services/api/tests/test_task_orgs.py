"""Who may add a task under an `org`: the guard indexing and authoring share."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import GithubInstallationGrant, Org, OrgMember, Task, User
from ge_api.services.authoring import AuthoringConflict, create_or_resume_new_draft
from ge_api.services.bundles import (
    TaskIdentityInAuthoring,
    index_prepared_bundle,
    ingest_bundle,
    prepare_bundle,
)
from ge_api.services.forks import ForkRefused, fork_task
from ge_api.services.orgs import OrgRefused, create_org, org_refusal
from ge_api.testing import write_bundle
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role

AUTHOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)


def _revise(root: Path, text: str) -> Path:
    """Change the instruction so the next ingest is a new version, not the same row."""
    (root / "instruction.md").write_text(f"t-bench-canary GUID 8f4c1a2e\n\n{text}\n")
    return root


async def _current(session, org: str, name: str) -> Task:
    """The version the default task list shows for `org/name`."""
    return await session.scalar(
        sa.select(Task).where(
            Task.org == org, Task.name == name, Task.superseded_by_task_id.is_(None)
        )
    )


async def test_a_stranger_cannot_supersede_another_authors_task(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The takeover TM-28 records: same `org/name`, other author, new content."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    first = await ingest_bundle(session, bundle_storage, AUTHOR, root)

    with pytest.raises(TaskIdentityInAuthoring, match="belongs to another author"):
        await ingest_bundle(
            session, bundle_storage, STRANGER, _revise(root, "Take it over.")
        )

    assert (await _current(session, "acme", "widget")).task_id == first.task.task_id


async def test_the_first_author_adds_versions(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """An author keeps publishing their own task."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    await ingest_bundle(session, bundle_storage, AUTHOR, root)

    second = await ingest_bundle(
        session, bundle_storage, AUTHOR, _revise(root, "Version two.")
    )

    assert second.created and second.task.version == 2


async def test_a_first_push_claims_its_org(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A solo author never sees an org screen: publishing claims the name."""
    await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "t", name="acme/a")
    )

    org = await session.get(Org, "acme")
    owner = await session.get(OrgMember, ("acme", AUTHOR.user_id))
    assert org is not None and org.created_by == AUTHOR.user_id
    assert owner is not None and owner.role == "owner"


async def test_an_admins_first_push_claims_nothing(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """An admin publishes anywhere, so their push makes no org; their tasks still keep
    contributors from adding a name there or claiming it."""
    await ingest_bundle(
        session, bundle_storage, ADMIN, write_bundle(tmp_path / "a", name="bench/a")
    )

    assert await session.get(Org, "bench") is None
    with pytest.raises(TaskIdentityInAuthoring, match="other authors"):
        await ingest_bundle(
            session,
            bundle_storage,
            AUTHOR,
            write_bundle(tmp_path / "b", name="bench/b"),
        )
    with pytest.raises(OrgRefused, match="other authors"):
        await create_org(session, AUTHOR.user_id, "bench", None)


async def test_an_admins_push_without_a_claim_still_meets_the_org_name_rule(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Skipping the claim keeps the name rule, so no org holds names drafts refuse."""
    with pytest.raises(TaskIdentityInAuthoring, match="must be letters"):
        await ingest_bundle(
            session,
            bundle_storage,
            ADMIN,
            write_bundle(tmp_path / "a", name="bad..org/a"),
        )


async def test_a_first_push_under_ones_own_id_claims_nothing(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A user's id is already theirs alone, so publishing under it makes no org."""
    mine = AUTHOR.user_id
    await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "a", name=f"{mine}/a")
    )

    assert await session.get(Org, mine) is None
    with pytest.raises(TaskIdentityInAuthoring, match="another user"):
        await ingest_bundle(
            session,
            bundle_storage,
            STRANGER,
            write_bundle(tmp_path / "b", name=f"{mine}/b"),
        )


async def test_a_new_name_in_someone_elses_org_is_refused(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Membership, not the free name, decides who adds to an org."""
    await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "a", name="acme/a")
    )

    with pytest.raises(TaskIdentityInAuthoring, match="not a member"):
        await ingest_bundle(
            session,
            bundle_storage,
            STRANGER,
            write_bundle(tmp_path / "b", name="acme/b"),
        )


async def test_a_member_adds_a_version_of_another_members_task(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Many users belong to one org, and each may version its tasks."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    await ingest_bundle(session, bundle_storage, AUTHOR, root)
    session.add(
        OrgMember(org="acme", user_id=STRANGER.user_id, added_by=AUTHOR.user_id)
    )
    await session.flush()

    second = await ingest_bundle(
        session, bundle_storage, STRANGER, _revise(root, "A member's version.")
    )

    assert second.task.version == 2


async def test_a_github_linked_member_needs_no_membership_row(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A grant on the org's GitHub Organization is membership, matched case-blind."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    await ingest_bundle(session, bundle_storage, AUTHOR, root)
    org = await session.get(Org, "acme")
    org.github_login, org.github_installation_id = "Acme-Inc", 101
    # The row `connect_github` writes for an Organization installation.
    session.add(
        GithubInstallationGrant(
            user_id=STRANGER.user_id,
            installation_id=101,
            account_login="acme-inc",
            account_type="Organization",
            github_user_id=7,
            repository_ids=[11],
        )
    )
    await session.flush()

    second = await ingest_bundle(
        session, bundle_storage, STRANGER, _revise(root, "Through GitHub.")
    )

    assert second.task.version == 2


async def test_an_org_holding_other_authors_tasks_is_not_claimable(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Nobody claims an org another author uses, not even an author who uses it too."""
    await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "a", name="old/a")
    )
    other = await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "b", name="old/b")
    )
    # Data from before the guard: two authors in one org, and no `orgs` row.
    other.task.contributor_id = STRANGER.user_id
    await session.flush()
    await session.execute(sa.delete(Org).where(Org.name == "old"))

    with pytest.raises(TaskIdentityInAuthoring, match="other authors' tasks"):
        await ingest_bundle(
            session, bundle_storage, AUTHOR, write_bundle(tmp_path / "c", name="old/c")
        )
    assert await session.get(Org, "old") is None


async def test_another_users_fork_does_not_block_claiming_an_org(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork kept in its parent's org cannot supersede, so it never blocks a claim."""
    parent = await ingest_bundle(
        session,
        bundle_storage,
        AUTHOR,
        write_bundle(tmp_path / "a", name="mine/a"),
        layered=True,
    )
    await session.execute(sa.delete(Org).where(Org.name == "mine"))
    await fork_task(session, bundle_storage, STRANGER, parent.task, name="a-copy")

    claimed = await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "b", name="mine/b")
    )

    assert claimed.created
    assert (await session.get(OrgMember, ("mine", AUTHOR.user_id))).role == "owner"


async def test_identical_bytes_from_a_stranger_mint_nothing(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Re-indexing an existing digest behaves as before: no version, no refusal."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    first = await ingest_bundle(session, bundle_storage, AUTHOR, root)

    again = await ingest_bundle(session, bundle_storage, STRANGER, root)

    assert not again.created and again.task.task_id == first.task.task_id


async def test_two_claims_of_one_org_resolve_to_one_owner(isolated_engine) -> None:
    """The second claimant waits on the org lock, then is refused, never a key error."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=AUTHOR.user_id, role=Role.CONTRIBUTOR),
                User(user_id=STRANGER.user_id, role=Role.CONTRIBUTOR),
            ]
        )
        await seed.commit()
    async with factory() as first, factory() as second, factory() as watching:
        for side in (first, second):
            await side.execute(sa.text("SET statement_timeout = '5s'"))
        pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
        assert await org_refusal(first, AUTHOR.user_id, "acme", "a") is None

        racing = asyncio.create_task(org_refusal(second, STRANGER.user_id, "acme", "b"))
        blocked = False
        for _ in range(100):
            blocked = (
                await watching.scalar(
                    sa.text(
                        "SELECT wait_event_type = 'Lock' FROM pg_stat_activity"
                        " WHERE pid = :pid"
                    ),
                    {"pid": pid},
                )
            ) is True
            if blocked or racing.done():
                break
            await asyncio.sleep(0.05)
        assert blocked, "the second claim did not wait on the org lock"
        await first.commit()
        assert "not a member" in (await racing or "")
    async with factory() as observer:
        owners = await observer.scalars(
            sa.select(OrgMember.user_id).where(OrgMember.org == "acme")
        )
        assert list(owners) == [AUTHOR.user_id]


async def test_a_new_task_draft_in_someone_elses_org_is_refused_at_creation(
    session, users, bundle_storage
) -> None:
    """The author learns at the start, not at the seal."""
    await create_or_resume_new_draft(
        session, bundle_storage, AUTHOR, org="acme", name="first"
    )

    with pytest.raises(AuthoringConflict, match="not a member"):
        await create_or_resume_new_draft(
            session, bundle_storage, STRANGER, org="acme", name="second"
        )
    assert (await session.get(OrgMember, ("acme", AUTHOR.user_id))).role == "owner"


async def _link_acme(session, bundle_storage, root: Path) -> None:
    """AUTHOR publishes `acme/widget`, and `acme` links to installation 101."""
    await ingest_bundle(session, bundle_storage, AUTHOR, root)
    org = await session.get(Org, "acme")
    org.github_login, org.github_installation_id = "acme-inc", 101
    await session.flush()


async def test_a_reused_github_login_on_another_installation_is_not_membership(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Logins can be renamed and reused, so membership keys on the installation."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    await _link_acme(session, bundle_storage, root)
    session.add(
        GithubInstallationGrant(
            user_id=STRANGER.user_id,
            installation_id=202,
            account_login="acme-inc",
            account_type="Organization",
            github_user_id=7,
            repository_ids=[11],
        )
    )
    await session.flush()

    with pytest.raises(TaskIdentityInAuthoring, match="belongs to another author"):
        await ingest_bundle(
            session, bundle_storage, STRANGER, _revise(root, "A new org, same login.")
        )


async def test_a_stale_github_grant_is_not_membership(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Someone who left the GitHub org stops counting once their grant ages out."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    await _link_acme(session, bundle_storage, root)
    session.add(
        GithubInstallationGrant(
            user_id=STRANGER.user_id,
            installation_id=101,
            account_login="acme-inc",
            account_type="Organization",
            github_user_id=7,
            repository_ids=[11],
            verified_at=datetime.now(UTC) - timedelta(days=31),
        )
    )
    await session.flush()

    with pytest.raises(TaskIdentityInAuthoring, match="belongs to another author"):
        await ingest_bundle(
            session, bundle_storage, STRANGER, _revise(root, "Left the org.")
        )


async def test_a_fork_into_another_org_needs_its_membership(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Only a fork kept in its parent's org skips the check; a chosen org does not."""
    await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "a", name="acme/a")
    )
    parent = await ingest_bundle(
        session,
        bundle_storage,
        ADMIN,
        write_bundle(tmp_path / "p", name="catalog/widget"),
        layered=True,
    )

    with pytest.raises(ForkRefused, match="not a member"):
        await fork_task(
            session, bundle_storage, STRANGER, parent.task, name="w", org="acme"
        )


async def test_a_fork_does_not_make_its_author_a_claimant_of_the_org(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Forking an author's task into their unclaimed org earns no claim on it."""
    parent = await ingest_bundle(
        session,
        bundle_storage,
        AUTHOR,
        write_bundle(tmp_path / "a", name="acme/a"),
        layered=True,
    )
    await session.execute(sa.delete(Org).where(Org.name == "acme"))
    await fork_task(session, bundle_storage, STRANGER, parent.task, name="a-copy")

    with pytest.raises(TaskIdentityInAuthoring, match="other authors' tasks"):
        await ingest_bundle(
            session,
            bundle_storage,
            STRANGER,
            write_bundle(tmp_path / "b", name="acme/b"),
        )


async def test_another_users_id_is_never_claimable_as_an_org(
    session, users, bundle_storage
) -> None:
    """Every draft and fork defaults to `org = user_id`, so a user's id is theirs;
    the guard reserves it, so their own draft there makes no org."""
    with pytest.raises(AuthoringConflict, match="another user"):
        await create_or_resume_new_draft(
            session, bundle_storage, STRANGER, org=AUTHOR.user_id, name="squat"
        )
    await create_or_resume_new_draft(
        session, bundle_storage, AUTHOR, org=AUTHOR.user_id, name="mine"
    )

    assert await session.get(Org, AUTHOR.user_id) is None


async def _canonical(session, bundle_storage, root: Path):
    """An admin's canonical publication of *root*, as Harbor dataset publish does."""
    prepared = await prepare_bundle(bundle_storage, root, layered=True)
    return await index_prepared_bundle(
        session, ADMIN, prepared, provenance=TaskProvenance.BENCHMARK_REFERENCE
    )


async def test_a_canonical_version_is_not_superseded_by_its_first_author(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A canonical version outranks the name's first author."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    await ingest_bundle(session, bundle_storage, AUTHOR, root)
    canonical = await _canonical(session, bundle_storage, _revise(root, "Canonical."))

    with pytest.raises(TaskIdentityInAuthoring, match="canonical"):
        await ingest_bundle(
            session, bundle_storage, AUTHOR, _revise(root, "Back to mine.")
        )

    assert (await _current(session, "acme", "widget")).task_id == canonical.task.task_id


async def test_a_canonical_version_stays_protected_after_its_publisher_is_demoted(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Protection is a fact of the version, not of its publisher's role today."""
    root = write_bundle(tmp_path / "t", name="acme/widget")
    await ingest_bundle(session, bundle_storage, AUTHOR, root)
    await _canonical(session, bundle_storage, _revise(root, "Canonical."))
    await session.execute(
        sa.update(User)
        .where(User.user_id == ADMIN.user_id)
        .values(role=Role.CONTRIBUTOR)
    )

    with pytest.raises(TaskIdentityInAuthoring, match="canonical"):
        await ingest_bundle(
            session, bundle_storage, AUTHOR, _revise(root, "Back to mine.")
        )


async def test_a_fork_kept_in_an_unclaimed_org_stays_its_authors_to_version(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork needs no membership in an unclaimed org, and its author versions it."""
    parent = await ingest_bundle(
        session,
        bundle_storage,
        AUTHOR,
        write_bundle(tmp_path / "p", name="open/widget"),
        layered=True,
    )
    await session.execute(sa.delete(Org).where(Org.name == "open"))
    fork = await fork_task(
        session, bundle_storage, STRANGER, parent.task, name="widget-mine"
    )

    second = await ingest_bundle(
        session,
        bundle_storage,
        STRANGER,
        _revise(write_bundle(tmp_path / "f", name="open/widget-mine"), "Mine."),
    )

    assert fork.task.qualified_name == "open/widget-mine"
    assert second.created and second.task.version == 2


async def test_a_non_member_cannot_fork_into_a_claimed_org(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Forks would otherwise squat names its members then cannot use."""
    parent = await ingest_bundle(
        session,
        bundle_storage,
        AUTHOR,
        write_bundle(tmp_path / "p", name="acme/widget"),
        layered=True,
    )

    with pytest.raises(ForkRefused, match="not a member"):
        await fork_task(
            session, bundle_storage, STRANGER, parent.task, name="squat", org="acme"
        )
    # Without a chosen org, the fork lands in the stranger's own instead.
    landed = await fork_task(session, bundle_storage, STRANGER, parent.task, name="w")
    assert landed.task.qualified_name == f"{STRANGER.user_id}/w"


async def test_an_org_member_cannot_supersede_a_strangers_fork_in_the_org(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork made while the org was unclaimed stays its author's after the claim."""
    parent = await ingest_bundle(
        session,
        bundle_storage,
        AUTHOR,
        write_bundle(tmp_path / "p", name="acme/widget"),
        layered=True,
    )
    await session.execute(sa.delete(Org).where(Org.name == "acme"))
    fork = await fork_task(session, bundle_storage, STRANGER, parent.task, name="copy")
    await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "n", name="acme/n")
    )

    with pytest.raises(TaskIdentityInAuthoring, match="belongs to another author"):
        await ingest_bundle(
            session,
            bundle_storage,
            AUTHOR,
            _revise(write_bundle(tmp_path / "f", name="acme/copy"), "Hide it."),
        )

    assert (await _current(session, "acme", "copy")).task_id == fork.task.task_id


async def test_another_authors_open_draft_blocks_a_claim(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A new-task draft from before the guard is prior use of the org, like a task."""
    await create_or_resume_new_draft(
        session, bundle_storage, STRANGER, org="shared", name="theirs"
    )
    await session.execute(sa.delete(Org).where(Org.name == "shared"))

    with pytest.raises(TaskIdentityInAuthoring, match="other authors"):
        await ingest_bundle(
            session,
            bundle_storage,
            AUTHOR,
            write_bundle(tmp_path / "t", name="shared/mine"),
        )


async def test_not_even_an_admin_claims_another_users_id(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A user's id is their default org; not even an admin may claim it."""
    with pytest.raises(OrgRefused, match="another user"):
        await create_org(session, ADMIN.user_id, AUTHOR.user_id, None)


async def test_a_fork_of_a_canonical_task_stays_its_authors_to_version(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Forks copy their parent's provenance, but a fork is never canonical."""
    parent = await _canonical(
        session, bundle_storage, write_bundle(tmp_path / "p", name="catalog/widget")
    )
    fork = await fork_task(session, bundle_storage, STRANGER, parent.task, name="mine")

    second = await ingest_bundle(
        session,
        bundle_storage,
        STRANGER,
        _revise(write_bundle(tmp_path / "f", name=fork.task.qualified_name), "Mine."),
    )

    assert fork.task.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert second.created and second.task.version == 2


async def test_a_removed_member_cannot_mint_their_open_draft(
    session, users, bundle_storage
) -> None:
    """Acceptance mints through this guard, so a draft opened before removal fails."""
    from ge_api.db.tables import DraftRevision, TaskDraft
    from ge_api.services.review import IllegalTransition, mint_task_from_revision
    from ge_core.models.review import ReviewState

    await create_or_resume_new_draft(
        session, bundle_storage, AUTHOR, org="acme", name="first"
    )
    session.add(
        OrgMember(org="acme", user_id=STRANGER.user_id, added_by=AUTHOR.user_id)
    )
    await session.flush()
    opened = await create_or_resume_new_draft(
        session, bundle_storage, STRANGER, org="acme", name="theirs"
    )
    await session.execute(
        sa.delete(OrgMember).where(
            OrgMember.org == "acme", OrgMember.user_id == STRANGER.user_id
        )
    )

    with pytest.raises(IllegalTransition):
        await mint_task_from_revision(
            session,
            bundle_storage,
            await session.get(TaskDraft, opened.draft_id),
            await session.get(DraftRevision, opened.current_revision_id),
            base_task=None,
            fork_parent=None,
            state=ReviewState.ACCEPTED,
            refused_from=ReviewState.IN_REVIEW,
        )


async def test_an_admin_claims_an_org_several_authors_share(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Legacy shared orgs stay unclaimed for contributors; an admin adopts them."""
    for name in ("a", "b"):
        await ingest_bundle(
            session,
            bundle_storage,
            AUTHOR,
            write_bundle(tmp_path / name, name=f"shared/{name}"),
        )
    # Two authors in one org, as data from before the guard looks.
    await session.execute(
        sa.update(Task)
        .where(Task.org == "shared", Task.name == "b")
        .values(contributor_id=STRANGER.user_id)
    )
    await session.execute(sa.delete(Org).where(Org.name == "shared"))

    view = await create_org(session, ADMIN.user_id, "shared", None)

    assert view.role == "owner"


async def test_a_bundle_cannot_claim_an_org_authoring_rejects(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Every claim path follows the org name rule, so no claimed org is unusable."""
    with pytest.raises(TaskIdentityInAuthoring, match="org name"):
        await ingest_bundle(
            session,
            bundle_storage,
            AUTHOR,
            write_bundle(tmp_path / "t", name="bad!org/widget"),
        )

    assert await session.get(Org, "bad!org") is None


async def test_a_forks_later_version_still_does_not_block_a_claim(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Only a fork's first version carries its lineage; the identity stays a fork."""
    parent = await ingest_bundle(
        session,
        bundle_storage,
        AUTHOR,
        write_bundle(tmp_path / "p", name="open/widget"),
        layered=True,
    )
    await session.execute(sa.delete(Org).where(Org.name == "open"))
    await fork_task(session, bundle_storage, STRANGER, parent.task, name="copy")
    await ingest_bundle(
        session,
        bundle_storage,
        STRANGER,
        _revise(write_bundle(tmp_path / "f", name="open/copy"), "Second."),
    )

    claimed = await ingest_bundle(
        session, bundle_storage, AUTHOR, write_bundle(tmp_path / "n", name="open/new")
    )

    assert claimed.created
    assert await session.get(Org, "open") is not None
