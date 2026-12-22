"""Repository source authorization and reads without network or database access."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from selected_reads_support import passes, selected_rows

from ge_api.db.tables import GithubInstallationGrant, RepoBenchmark, RepoSource
from ge_api.services import repo_sources as service
from ge_core.github_app import (
    GithubFileMissing,
    GithubInstallationGone,
    GithubPermissionsNotApproved,
    GithubRepositoryUnavailable,
    Repository,
    TreeEntry,
    WriteToken,
)
from ge_core.ports.identity import Principal, Role

MOMENT = datetime(2026, 12, 8, 12, tzinfo=UTC)
SOURCE_ID = UUID("00000000-0000-0000-0000-000000000001")
OTHER_ID = UUID("00000000-0000-0000-0000-000000000002")


async def test_authorize_access_uses_source_ids_before_returning_repository():
    """The owner's current access is checked against the requested repository."""
    source = SimpleNamespace(
        installation_id=11, github_repo_id=22, github_user_id=33, full_name="old/name"
    )
    repository = Repository(22, "new/name", "main", True)

    async def token(installation_id, repository_id):
        """Mint only for the installation and repository that belong together."""
        return {(11, 22): "repo-token"}[(installation_id, repository_id)]

    async def lookup(received_token, repository_id):
        """Return the repository named by the scoped token and id."""
        return {("repo-token", 22): repository}[(received_token, repository_id)]

    async def access(received_token, full_name, github_user_id):
        """Only the owner of the current repository name has access."""
        return (received_token, full_name, github_user_id) == (
            "repo-token",
            "new/name",
            33,
        )

    github = SimpleNamespace(
        installation_token=AsyncMock(side_effect=token),
        repository=AsyncMock(side_effect=lookup),
        can_read=AsyncMock(side_effect=access),
    )
    calls = Mock()
    for name in ("installation_token", "repository", "can_read"):
        calls.attach_mock(getattr(github, name), name)
    assert await service.authorize_source_access(source, github) == (
        "repo-token",
        repository,
    )
    assert calls.mock_calls == [
        call.installation_token(11, 22),
        call.repository("repo-token", 22),
        call.can_read("repo-token", "new/name", 33),
    ]


def source_row(
    source_id=SOURCE_ID, *, owner="alice", repo=22, path="old/se.toml", branch="main"
):
    """A transient source with the fields its table requires."""
    return RepoSource(
        source_id=source_id,
        owner_id=owner,
        installation_id=11,
        github_repo_id=repo,
        full_name="old/name",
        default_branch=branch,
        github_user_id=33,
        manifest_path=path,
        snapshot={"status": "found"},
        snapshot_stale_at=None,
        created_at=MOMENT,
    )


def grant_row(*, user="alice", installation=11, age=timedelta(minutes=30), repos=(22,)):
    """A transient installation grant at the fake transaction's clock."""
    return GithubInstallationGrant(
        user_id=user,
        installation_id=installation,
        account_login="alice",
        account_type="User",
        github_user_id=33,
        repository_ids=list(repos),
        verified_at=MOMENT - age,
    )


class Rows:
    """Transient table values filtered by each supplied SQLAlchemy statement."""

    def __init__(self, *, grants=(), sources=(), links=()):
        """Keep the three tables independently and record applied statements."""
        self.grants, self.sources, self.links = list(grants), list(sources), list(links)
        self.statements = []
        self.deleted = []
        self.flush = AsyncMock()

    def selected(self, statement):
        """The rows the statement selects, with now() fixed to the test clock."""
        stored = [*self.grants, *self.sources, *self.links]
        return selected_rows(statement, stored, now=MOMENT)

    async def scalar(self, statement):
        """Select one value or apply the source upsert and its returning column."""
        self.statements.append(statement)
        if isinstance(statement, sa.sql.dml.Insert):
            assert statement.entity_description["entity"] is RepoSource
            values = {
                column.key: value.value for column, value in statement._values.items()
            }
            conflict = statement._post_values_clause
            target = conflict.inferred_target_elements
            unique_keys = [
                {column.key for column in constraint.columns}
                for constraint in RepoSource.__table__.constraints
                if isinstance(
                    constraint, (sa.UniqueConstraint, sa.PrimaryKeyConstraint)
                )
            ]
            if set(target) not in unique_keys:
                raise sa.exc.ProgrammingError(
                    "", {}, ValueError("no matching unique constraint")
                )
            existing = next(
                (
                    row
                    for row in self.sources
                    if all(getattr(row, key) == values[key] for key in target)
                ),
                None,
            )
            if existing is None:
                existing = RepoSource(
                    source_id=SOURCE_ID, snapshot=None, snapshot_stale_at=None, **values
                )
                self.sources.append(existing)
            else:
                for key, expression in conflict.update_values_to_set:
                    assert expression.table.name == "excluded"
                    setattr(existing, key, values[expression.key])
            assert len(statement._returning) == 1
            return getattr(existing, statement._returning[0].key)
        found = self.selected(statement)
        return found[0][0] if found else None

    async def scalars(self, statement):
        """Return all matching entities for a source list."""
        self.statements.append(statement)
        return [row[0] for row in self.selected(statement)]

    async def execute(self, statement):
        """Answer projected selects or update links passing the filter."""
        self.statements.append(statement)
        if isinstance(statement, sa.sql.dml.Update):
            assert statement.entity_description["entity"] is RepoBenchmark
            found = [row for row in self.links if passes(row, statement, now=MOMENT)]
            for row in found:
                for column, value in statement._values.items():
                    setattr(row, column.key, value.value)
            return SimpleNamespace(rowcount=len(found))
        selected = self.selected(statement)
        return SimpleNamespace(first=lambda: selected[0] if selected else None)

    async def get(self, entity, key, **kwargs):
        """Lookup the requested entity by its primary key."""
        assert entity is RepoSource
        assert set(kwargs) <= {"populate_existing", "options"}
        return next((row for row in self.sources if row.source_id == key), None)

    async def delete(self, row):
        """Record removal of the source the service resolved."""
        self.deleted.append(row)


def github_double(*, accessible=True, token_error=None):
    """An input-aware GitHub app serving one installation and repository."""
    repo = Repository(22, "new/name", "next", True)

    async def token(installation_id, github_repo_id):
        """Return the matching repository token or an installation error."""
        assert (installation_id, github_repo_id) == (11, 22)
        if token_error:
            raise token_error
        return "repo-token"

    async def repository(token, github_repo_id):
        """Find the one repository the token names."""
        return {("repo-token", 22): repo}[(token, github_repo_id)]

    async def can_read(token, name, github_user_id):
        """The caller can read only the checked repository, when enabled."""
        return accessible and (token, name, github_user_id) == (
            "repo-token",
            "new/name",
            33,
        )

    return SimpleNamespace(
        installation_token=AsyncMock(side_effect=token),
        repository=AsyncMock(side_effect=repository),
        can_read=AsyncMock(side_effect=can_read),
    )


@pytest.mark.parametrize("failure", ["gone", "unavailable", "no-access"])
async def test_authorize_access_refusals_do_not_disclose_new_name(failure):
    """A disconnected app or revoked access never returns the repository."""
    error = (
        GithubInstallationGone("removed")
        if failure == "gone"
        else GithubRepositoryUnavailable("not installed")
        if failure == "unavailable"
        else None
    )
    github = github_double(accessible=failure != "no-access", token_error=error)
    with pytest.raises(service.SourceUnavailable) as caught:
        await service.authorize_source_access(source_row(), github)
    assert caught.value.status == (
        "no-access" if failure == "no-access" else "disconnected"
    )
    if failure == "no-access":
        assert "old/name" in str(caught.value)
        assert "new/name" not in str(caught.value)
    else:
        github.repository.assert_not_awaited()


def writing_double(*, writer=True, write_error=None, **reads):
    """The GitHub double with a write token and the owner's write permission."""
    github = github_double(**reads)

    async def can_write(token, name, github_user_id):
        """Whether the owner may push, asked with the read token."""
        assert (token, name, github_user_id) == ("repo-token", "new/name", 33)
        return writer

    async def write_token(installation_id, github_repo_id):
        """The write token for the one repository, or GitHub's refusal."""
        assert (installation_id, github_repo_id) == (11, 22)
        if write_error:
            raise write_error
        return WriteToken("write-token")

    github.can_write = AsyncMock(side_effect=can_write)
    github.write_token = AsyncMock(side_effect=write_token)
    return github


async def test_a_write_token_is_minted_for_an_owner_who_may_write():
    """The owner gets the write token and the repository's current name."""
    write, repository = await service.authorize_source_write(
        source_row(), writing_double()
    )
    assert (write.token, repository.full_name) == ("write-token", "new/name")


@pytest.mark.parametrize("reads", [{"accessible": False}, {"writer": False}])
async def test_no_write_token_exists_for_an_owner_who_may_not_write(reads):
    """The App may write where the owner may not, so their own access decides first."""
    github = writing_double(**reads)
    with pytest.raises(service.SourceUnavailable) as caught:
        await service.authorize_source_write(source_row(), github)
    assert caught.value.status == "no-access"
    assert "old/name" in str(caught.value)
    assert "new/name" not in str(caught.value)
    github.write_token.assert_not_awaited()


@pytest.mark.parametrize(
    "error", [GithubInstallationGone("gone"), GithubRepositoryUnavailable("left")]
)
async def test_an_app_removed_before_the_write_token_reads_as_disconnected(error):
    """The App can go between the read check and the write token."""
    with pytest.raises(service.SourceUnavailable) as caught:
        await service.authorize_source_write(
            source_row(), writing_double(write_error=error)
        )
    assert caught.value.status == "disconnected"


async def test_unapproved_permissions_are_not_reported_as_a_disconnect():
    """The link to approve them must reach the user, not "disconnected"."""
    error = GithubPermissionsNotApproved("approve at https://github.com/x")
    with pytest.raises(GithubPermissionsNotApproved, match="https://github.com/x"):
        await service.authorize_source_write(
            source_row(), writing_double(write_error=error)
        )


async def test_authorize_source_lost_before_rename():
    """A deletion during authorization stops the rename before changing the row."""
    source, session = source_row(), AsyncMock()
    session.get.return_value = None
    with pytest.raises(service.RepoSourceNotFound, match=str(SOURCE_ID)):
        await service.authorize_source(session, source, github_double())
    assert (source.full_name, source.default_branch) == ("old/name", "main")
    session.flush.assert_not_awaited()


@pytest.mark.parametrize("moved", [("later/name", "main"), ("old/name", "later")])
async def test_authorize_source_keeps_a_concurrent_change(moved):
    """Refreshing the same ORM object must preserve a newer name or branch as a pair."""
    source, session = source_row(), AsyncMock()

    def refresh(*args, **kwargs):
        """Simulate populate_existing on the identity already held by this session."""
        source.full_name, source.default_branch = moved
        return source

    session.get.side_effect = refresh
    assert (
        await service.authorize_source(session, source, github_double()) == "repo-token"
    )
    assert (source.full_name, source.default_branch) == moved


@pytest.mark.parametrize("ref", [None, "topic"])
async def test_manifest_source_disappears_during_authorization(ref):
    """Both explicit and default manifest reads map a lost rename to 404."""
    from ge_api.routers.repo_sources import read_source_manifest

    session = AsyncMock()
    session.scalar.return_value = source_row()
    session.get.return_value = None
    github = github_double()
    github.head_commit = AsyncMock(side_effect=GithubFileMissing("empty"))
    with pytest.raises(HTTPException) as caught:
        await read_source_manifest(
            Principal(user_id="alice", role=Role.CONTRIBUTOR),
            session,
            github,
            SOURCE_ID,
            ref,
        )
    assert caught.value.status_code == 404
    github.head_commit.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("name", "branch", "changed"),
    [
        ("old/name", "main", True),
        ("new/name", "main", True),
        ("old/name", "next", True),
        ("new/name", "next", False),
    ],
)
async def test_authorize_source_flushes_only_authorized_metadata_changes(
    name, branch, changed
):
    """An authorized rename is saved, while an unchanged repository is not flushed."""
    source, github, session = source_row(branch=branch), github_double(), AsyncMock()
    source.full_name = name

    def lock(*args, **kwargs):
        """The row is still clean when the authorized read takes the lock."""
        github.can_read.assert_awaited_once()
        assert (source.full_name, source.default_branch) == (name, branch)
        return source

    session.get.side_effect = lock
    assert await service.authorize_source(session, source, github) == "repo-token"
    assert (source.full_name, source.default_branch) == ("new/name", "next")
    assert session.flush.await_count == int(changed)
    if changed:
        session.get.assert_awaited_once_with(
            RepoSource,
            SOURCE_ID,
            with_for_update={"key_share": True},
            populate_existing=True,
        )
    else:
        session.get.assert_not_awaited()


async def test_authorize_source_refusal_does_not_write_new_name():
    """A failed authorization leaves the old repository name and branch untouched."""
    source, github, session = source_row(), github_double(accessible=False), Rows()
    with pytest.raises(service.SourceUnavailable):
        await service.authorize_source(session, source, github)
    assert (source.full_name, source.default_branch) == ("old/name", "main")
    session.flush.assert_not_awaited()


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "other-user",
        "other-installation",
        "stale",
        "repository-not-listed",
        "expired-boundary",
    ],
)
async def test_add_source_refuses_without_current_grant(case):
    """A different or expired grant cannot authorize adding this repository."""
    grants = {
        "missing": [],
        "other-user": [grant_row(user="bob")],
        "other-installation": [grant_row(installation=12)],
        "stale": [grant_row(age=timedelta(hours=2))],
        "expired-boundary": [grant_row(age=timedelta(hours=1))],
        "repository-not-listed": [grant_row(repos=(23,))],
    }[case]
    session, github = Rows(grants=grants), github_double()
    with pytest.raises(service.RepoSourceRefused, match="connect GitHub again"):
        await service.add_repo_source(
            session,
            Principal(user_id="alice", role=Role.CONTRIBUTOR),
            github,
            installation_id=11,
            github_repo_id=22,
            manifest_path=None,
        )
    github.installation_token.assert_not_awaited()
    assert not session.sources


@pytest.mark.parametrize("case", ["token-unavailable", "no-access"])
async def test_add_source_checks_current_github_access_before_writing(case):
    """Even a live grant cannot authorize a repository GitHub now refuses."""
    session = Rows(
        grants=[grant_row(), grant_row(user="bob"), grant_row(installation=12)]
    )
    github = github_double(
        accessible=case != "no-access",
        token_error=GithubRepositoryUnavailable("gone")
        if case == "token-unavailable"
        else None,
    )
    with pytest.raises(service.RepoSourceRefused, match="connect GitHub again"):
        await service.add_repo_source(
            session,
            Principal(user_id="alice", role=Role.CONTRIBUTOR),
            github,
            installation_id=11,
            github_repo_id=22,
            manifest_path=None,
        )
    assert not session.sources
    assert not any(
        isinstance(statement, sa.sql.dml.Insert) for statement in session.statements
    )


@pytest.mark.parametrize(
    "case", ["new", "readd-no-path", "readd-moved", "readd-occupied"]
)
async def test_add_source_upserts_the_owned_repo_and_moves_only_unclaimed_link(case):
    """A re-add keeps its path unless named and moves only its old link."""
    existing = source_row() if case != "new" else None
    decoys = [source_row(OTHER_ID, owner="bob"), source_row(UUID(int=3), repo=23)]
    old_link = RepoBenchmark(
        benchmark_id=UUID(int=4), source_id=SOURCE_ID, manifest_path="old/se.toml"
    )
    other_link = RepoBenchmark(
        benchmark_id=UUID(int=5), source_id=OTHER_ID, manifest_path="old/se.toml"
    )
    links = [other_link] if case == "new" else [old_link, other_link]
    if case == "readd-occupied":
        links.append(
            RepoBenchmark(
                benchmark_id=UUID(int=6),
                source_id=SOURCE_ID,
                manifest_path="new/se.toml",
            )
        )
    session = Rows(
        grants=[grant_row(), grant_row(user="bob"), grant_row(installation=12)],
        sources=([existing] if existing else []) + decoys,
        links=links,
    )
    github = github_double()
    path = "new/se.toml" if case in ("readd-moved", "readd-occupied") else None
    found = await service.add_repo_source(
        session,
        Principal(user_id="alice", role=Role.CONTRIBUTOR),
        github,
        installation_id=11,
        github_repo_id=22,
        manifest_path=path,
    )
    assert found is (existing if existing else session.sources[-1])
    assert (
        found.owner_id,
        found.installation_id,
        found.github_repo_id,
        found.full_name,
        found.default_branch,
        found.github_user_id,
    ) == ("alice", 11, 22, "new/name", "next", 33)
    assert found.manifest_path == (
        "se.toml" if case == "new" else path or "old/se.toml"
    )
    if existing:
        assert found.snapshot is None and found.snapshot_stale_at is not None
    assert old_link.manifest_path == (
        "new/se.toml" if case == "readd-moved" else "old/se.toml"
    )
    assert other_link.manifest_path == "old/se.toml"
    assert decoys[0].full_name == decoys[1].full_name == "old/name"


@pytest.mark.parametrize("case", ["owner", "other", "admin", "missing"])
async def test_load_source_respects_id_and_owner_filters(case):
    """A normal caller reads their own source; an admin can read another's."""
    own, other = source_row(), source_row(OTHER_ID, owner="bob")
    session = Rows(sources=[other, own])
    role = Role.ADMIN if case == "admin" else Role.CONTRIBUTOR
    requested = (
        OTHER_ID
        if case in ("other", "admin")
        else UUID(int=99)
        if case == "missing"
        else SOURCE_ID
    )
    principal = Principal(user_id="alice", role=role)
    if case in ("other", "missing"):
        with pytest.raises(service.RepoSourceNotFound):
            await service.load_repo_source(session, principal, requested)
    else:
        assert await service.load_repo_source(session, principal, requested) is (
            other if case == "admin" else own
        )


async def test_delete_source_resolves_ownership_before_deleting():
    """A different owner's source is never passed to session.delete."""
    own, other = source_row(), source_row(OTHER_ID, owner="bob")
    session, principal = (
        Rows(sources=[other, own]),
        Principal(user_id="alice", role=Role.CONTRIBUTOR),
    )
    with pytest.raises(service.RepoSourceNotFound):
        await service.delete_repo_source(session, principal, OTHER_ID)
    assert session.deleted == []
    await service.delete_repo_source(session, principal, SOURCE_ID)
    assert session.deleted == [own]


@pytest.mark.parametrize("case", ["found", "missing"])
async def test_load_source_by_id_uses_requested_primary_key(case):
    """A worker reads the requested source or gets the missing-source error."""
    source = source_row()
    session = Rows(sources=[source, source_row(OTHER_ID, owner="bob")])
    key = SOURCE_ID if case == "found" else UUID(int=99)
    if case == "found":
        assert await service.load_repo_source_by_id(session, key) is source
    else:
        with pytest.raises(service.RepoSourceNotFound):
            await service.load_repo_source_by_id(session, key)


async def test_list_source_filters_owner_and_case_insensitive_name():
    """A case-insensitive name search never includes another owner's source."""
    match = source_row()
    match.full_name = "Owner/MiXeD"
    match.created_at = MOMENT
    older = source_row(UUID(int=4), repo=44)
    older.full_name = "owner/mixed"
    older.created_at = MOMENT - timedelta(days=1)
    other_owner = source_row(OTHER_ID, owner="bob")
    other_owner.full_name = "OWNER/MIXED"
    other_name = source_row(UUID(int=5), repo=55)
    other_name.full_name = "owner/other"
    session = Rows(sources=[older, other_owner, other_name, match])
    found = await service.list_repo_sources(
        session,
        Principal(user_id="alice", role=Role.CONTRIBUTOR),
        full_name="OWNER/mixed",
    )
    assert found == [match, older]


@pytest.mark.parametrize(
    "case", ["missing-ref", "missing-file", "too-large", "invalid", "found"]
)
async def test_manifest_at_uses_requested_commit_and_reports_errors(case):
    """The named ref and path determine the manifest status and content."""
    source = source_row()
    manifest = (
        b'schema = 1\n[generate]\ncommand = ["echo", "ok"]\noutput = "tasks"\n'
        b'[pipeline]\ndigest_command = ["echo", "hash"]\n'
    )

    async def head(token, name, ref):
        """Resolve only the requested branch on this repository."""
        assert (token, name, ref) == ("repo-token", "old/name", "feature")
        if case == "missing-ref":
            raise GithubFileMissing("no branch")
        return "a" * 40

    async def read(token, name, path, commit, limit):
        """Read the named manifest or report a missing or oversized file."""
        assert (token, name, commit, limit) == (
            "repo-token",
            "old/name",
            "a" * 40,
            service.MAX_MANIFEST_BYTES,
        )
        if case == "too-large":
            raise ValueError("manifest too large")
        if case == "missing-file" or path != "folder/se.toml":
            raise GithubFileMissing(path)
        return b"not valid = [" if case == "invalid" else manifest

    github = SimpleNamespace(
        head_commit=AsyncMock(side_effect=head), read_file=AsyncMock(side_effect=read)
    )
    report = await service.manifest_at(
        source, github, "repo-token", "feature", "folder/se.toml"
    )
    assert report.path == "folder/se.toml"
    assert (
        report.status
        == {
            "missing-ref": "missing",
            "missing-file": "missing",
            "too-large": "invalid",
            "invalid": "invalid",
            "found": "found",
        }[case]
    )
    if case == "found":
        assert report.manifest is not None
        assert report.manifest.generate is not None
        assert report.manifest.generate.output == "tasks"
        assert report.tasks_root() == "tasks"
        assert report.commit == "a" * 40
    elif case == "missing-ref":
        github.read_file.assert_not_awaited()
        assert "no branch" in report.reason
    else:
        assert report.reason
        assert report.tasks_root() == "evals"


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "fresh"])
async def test_commit_tree_reuses_or_reads_the_exact_commit(cached):
    """A cached tree is reused; a missing tree is fetched for the report commit."""
    tree = [TreeEntry("readme.md", "100644", "blob", "b" * 40, 4)]

    async def get_tree(token, name, commit):
        """Return the tree only for its repository and commit."""
        assert (token, name, commit) == ("repo-token", "old/name", "a" * 40)
        return tree

    github = SimpleNamespace(tree=AsyncMock(side_effect=get_tree))
    report = service.ManifestReport(
        "found", commit="a" * 40, tree=tree if cached else None
    )
    assert await service.commit_tree(report, github, "repo-token", "old/name") == tree
    assert github.tree.await_count == int(not cached)


async def test_unknown_snapshot_event_never_queries():
    """An event naming no repositories or installations updates nothing."""
    session = SimpleNamespace(scalars=AsyncMock())
    assert await service.mark_snapshot_stale(session, "unrelated", {}) == []
    session.scalars.assert_not_awaited()


@pytest.mark.parametrize("keep", [False, True])
async def test_committed_team_collection_skips_plugin_manifests(keep):
    """Retain independent sets and diagnostics while ignoring workflow metadata."""
    docs = {
        "se.toml": b'schema=1\n[tasks]\nroot="suites"\nkind="team"',
        "plugins/example/se.toml": b'schema=2\n[team]\nlead="lead"',
        "suites/a/task/team/plugins/example/se.toml": b'schema=2\n[team]\nlead="lead"',
        "other/se.toml": b"schema=1",
        "legacy/se.toml": b'schema=2\n[team]\nlead="lead"',
        "legacy/ge.toml": b'schema=1\n[tasks]\nroot="cases"\nkind="team"',
    }

    async def read(token, name, path, commit, limit):
        """Serve the exact path requested from the repository tree."""
        return docs[path]

    github = Mock(
        head_commit=AsyncMock(return_value="a" * 40),
        tree=AsyncMock(
            return_value=[
                TreeEntry(p, "100644", "blob", "b" * 40, len(v))
                for p, v in docs.items()
            ]
        ),
        read_file=read,
    )
    reports = await service.eval_sets(
        source_row(path="se.toml"), github, "token", "main", keep_manifests=keep
    )
    assert [(r.path, r.status, r.tasks_root()) for r in reports] == [
        ("legacy/se.toml", "found", "cases"),
        ("other/se.toml", "invalid", "evals"),
        ("se.toml", "found", "suites"),
    ]


async def test_root_workflow_manifest_uses_default_committed_tasks():
    """A plugin repository with its own workflow at root still exports evals/."""
    github = Mock(
        head_commit=AsyncMock(return_value="a" * 40),
        tree=AsyncMock(
            return_value=[TreeEntry("se.toml", "100644", "blob", "b" * 40, 40)]
        ),
        read_file=AsyncMock(return_value=b'schema=2\n[team]\nlead="lead"'),
    )
    reports = await service.eval_sets(
        source_row(path="se.toml"), github, "token", "main"
    )
    assert [(r.path, r.status, r.tasks_root()) for r in reports] == [
        ("se.toml", "missing", "evals")
    ]
