"""Decisions in `repo_sources` a connect or a manifest listing makes."""

from __future__ import annotations

from typing import cast
from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.repo_sources import RepoSource
from ge_api.services.repo_sources import (
    _invalidate_moved_snapshot,
    _manifests_listed,
    connect_github,
    eval_sets,
    github_app_config,
)
from ge_api.settings import ApiSettings
from ge_cli_core.repo_manifest import DEFAULT_MANIFEST_PATH
from ge_core.github_app import (
    Connection,
    GithubApp,
    GithubFileMissing,
    Installation,
    Repository,
    TreeEntry,
)
from ge_core.ports.identity import Principal, Role

MANIFEST = b"""
schema = 1
[generate]
command = ["echo", "tasks"]
output = "evals"
[pipeline]
digest_command = ["echo", "digest"]
"""
COMMIT = "a" * 40


def _blob(path: str) -> TreeEntry:
    """A blob the manifest listing can name."""
    return TreeEntry(path, "100644", "blob", "b" * 40, 1)


def test_the_newest_manifest_name_in_a_folder_wins() -> None:
    """`se.toml` is kept when the same folder also has the older `ge.toml`."""
    listed = _manifests_listed(
        [_blob("evals/ge.toml"), _blob("evals/se.toml"), _blob("readme.md")]
    )
    assert listed == ["evals/se.toml"]


def test_a_manifest_path_an_import_cannot_name_is_skipped() -> None:
    """A path with `..` is not a set an import can store."""
    assert _manifests_listed([_blob("../se.toml")]) == []


def test_a_re_add_that_moves_the_manifest_path_clears_the_old_snapshot() -> None:
    """The previous path's sets must not stay stored as a clean snapshot."""
    row = RepoSource(
        manifest_path="new/se.toml",
        default_branch="main",
        snapshot={"status": "found", "sets": []},
        snapshot_stale_at=None,
    )

    _invalidate_moved_snapshot(row, "old/se.toml", "main")

    assert row.snapshot is None
    assert row.snapshot_stale_at is not None


def test_a_re_add_with_the_same_manifest_path_keeps_the_snapshot() -> None:
    """Nothing changed, so the stored snapshot stays valid."""
    row = RepoSource(
        manifest_path="se.toml",
        default_branch="main",
        snapshot={"status": "found", "sets": []},
        snapshot_stale_at=None,
    )

    _invalidate_moved_snapshot(row, "se.toml", "main")

    assert row.snapshot is not None
    assert row.snapshot_stale_at is None


def test_a_re_add_that_moves_the_default_branch_clears_the_old_snapshot() -> None:
    """A branch move is a new set of sets even when the path is unchanged."""
    row = RepoSource(
        manifest_path="se.toml",
        default_branch="next",
        snapshot={"status": "found", "sets": []},
        snapshot_stale_at=None,
    )

    _invalidate_moved_snapshot(row, "se.toml", "main")

    assert row.snapshot is None
    assert row.snapshot_stale_at is not None


def test_a_missing_app_setting_is_no_config() -> None:
    """Any unset GitHub App part leaves repo sources off."""
    settings = ApiSettings.model_construct(
        github_app_id=4242,
        github_app_slug="example-app",
        github_app_client_id="client-id",
        github_app_client_secret=SecretStr("made-up-client-secret"),
        github_app_private_key=None,
    )
    assert github_app_config(settings) is None


def test_a_complete_app_config_unwraps_the_made_up_key() -> None:
    """The config holds the PEM text, not the settings wrapper."""
    pem = "-----BEGIN PRIVATE KEY-----\nmade-up-key-body\n-----END PRIVATE KEY-----\n"
    settings = ApiSettings.model_construct(
        github_app_id=4242,
        github_app_slug="example-app",
        github_app_client_id="client-id",
        github_app_client_secret=SecretStr("made-up-client-secret"),
        github_app_private_key=SecretStr(pem),
    )
    config = github_app_config(settings)
    assert config is not None
    assert config.app_id == 4242
    assert config.slug == "example-app"
    assert config.private_key == pem


class _Git(GithubApp):
    """The commit, tree, and manifest bytes an eval-set read asks for."""

    def __init__(
        self,
        *,
        missing: bool = False,
        truncated: bool = False,
        tree: list[TreeEntry] | None = None,
        files: dict[str, bytes] | None = None,
    ) -> None:
        """What each GitHub call answers."""
        self.missing = missing
        self.truncated = truncated
        self.entries = tree or []
        self.files = files or {}

    async def head_commit(self, token: str, full_name: str, ref: str) -> str:
        """The commit, or a missing ref."""
        del token, full_name, ref
        if self.missing:
            raise GithubFileMissing("no such ref")
        return COMMIT

    async def tree(self, token: str, full_name: str, tree_ish: str) -> list[TreeEntry]:
        """The tree, or a truncated listing."""
        del token, full_name, tree_ish
        if self.truncated:
            raise ValueError("truncated")
        return self.entries

    async def read_file(
        self, token: str, full_name: str, path: str, ref: str, max_bytes: int
    ) -> bytes:
        """One file, or a missing path."""
        del token, full_name, ref, max_bytes
        if path not in self.files:
            raise GithubFileMissing(path)
        return self.files[path]


def _source(path: str = DEFAULT_MANIFEST_PATH) -> RepoSource:
    """A connected repository whose manifest is at *path*."""
    return RepoSource(
        source_id=uuid4(),
        owner_id="owner",
        installation_id=1,
        github_repo_id=2,
        full_name="example/repo",
        default_branch="main",
        github_user_id=3,
        manifest_path=path,
    )


async def test_a_missing_commit_is_a_missing_set() -> None:
    """A ref GitHub does not have is one missing report for the source's path."""
    reports = await eval_sets(_source(), _Git(missing=True), "token", "main")
    assert [report.status for report in reports] == ["missing"]
    assert reports[0].path == DEFAULT_MANIFEST_PATH
    assert reports[0].reason is not None
    assert "no such ref" in reports[0].reason


async def test_a_source_at_its_own_path_does_not_list_the_tree() -> None:
    """A non-default manifest path is that one file, even when the tree has others."""
    github = _Git(tree=[_blob("se.toml")], files={})
    reports = await eval_sets(_source("custom/se.toml"), github, "token", "main")
    assert len(reports) == 1
    assert reports[0].path == "custom/se.toml"
    assert reports[0].status == "missing"


async def test_a_truncated_tree_still_reads_the_default_manifest() -> None:
    """A truncated listing still reads the root manifest rather than reporting none."""
    github = _Git(truncated=True, files={DEFAULT_MANIFEST_PATH: MANIFEST})
    reports = await eval_sets(_source(), github, "token", "main")
    assert len(reports) == 1
    assert reports[0].status == "found"
    assert reports[0].path == DEFAULT_MANIFEST_PATH


async def test_a_tree_with_no_manifest_says_so() -> None:
    """A tree that lists no manifest is a missing set, not an empty answer."""
    github = _Git(tree=[_blob("readme.md")])
    reports = await eval_sets(_source(), github, "token", "main")
    assert len(reports) == 1
    assert reports[0].status == "missing"
    assert reports[0].reason is not None
    assert "no se.toml" in reports[0].reason


class _Grants:
    """The previous installation grants a connect reads, and nothing for its writes."""

    def __init__(self, rows: list[tuple[int, list[int]]]) -> None:
        """`(installation id, repository ids)` already stored."""
        self.rows = rows

    async def execute(self, statement: object):
        """The grant read returns those rows; a write returns nothing."""
        selected = getattr(statement, "selected_columns", None)
        keys = [getattr(column, "key", None) for column in selected or []]
        if "installation_id" in keys and "repository_ids" in keys:

            class _Rows:
                """The tuples the select yields."""

                def tuples(self) -> _Rows:
                    """This result is already tuples."""
                    return self

                def all(self) -> list[tuple[int, list[int]]]:
                    """The staged grants."""
                    return rows

            rows = self.rows
            return _Rows()
        return None


def _repo(repo_id: int) -> Repository:
    """A repository the installation lists."""
    return Repository(repo_id, f"example/repo-{repo_id}", "main", False)


async def test_added_repos_are_the_ones_the_previous_grant_did_not_list() -> None:
    """A reconnect adds a repo the stored grant omitted and keeps one it listed."""
    installation = Installation(7, "example", "Organization")
    connection = Connection(99, [(installation, [_repo(11), _repo(22)])])

    class _GitHub:
        """The installations the OAuth code reaches."""

        async def user_installations(self, code: str) -> Connection:
            """The staged connection."""
            del code
            return connection

    added = (
        await connect_github(
            cast(AsyncSession, _Grants([(7, [11])])),
            Principal(user_id="owner", role=Role.CONTRIBUTOR),
            cast(GithubApp, _GitHub()),
            code="made-up-code",
        )
    ).added
    assert added == frozenset({22})
    # Review note (github-actions, PR 3453): the grant delete and upsert are SQL.
    # This epic does not assert those statements. This test owns `added`, the
    # repo ids the previous grant did not list.


async def test_metadata_reason_survives_a_missing_older_name() -> None:
    """An explicit path reports which metadata it skipped."""
    for raw, reason in (
        (b"[sandbox]", "sandbox manifest only, not an eval set"),
        (b"schema=2\n[team]", "schema 2 describes a team plugin"),
    ):
        path = "custom/se.toml"
        github = _Git(files={path: raw})
        (report,) = await eval_sets(_source(path), github, "token", "main")
        assert (report.status, report.path, report.reason) == ("missing", path, reason)


async def test_sandbox_does_not_mask_an_eval_or_break_the_default_set() -> None:
    """Filter metadata during full and snapshot reads, retaining older eval files."""
    files = {"se.toml": b"[sandbox]"}
    for keep in (True, False):
        github = _Git(tree=[_blob(p) for p in files], files=files)
        (report,) = await eval_sets(
            _source(), github, "token", "main", keep_manifests=keep
        )
        assert (report.status, report.tasks_root()) == ("missing", "evals")
    files.update({"ge.toml": MANIFEST, "other/se.toml": b"[sandbox]"})
    github = _Git(tree=[_blob(p) for p in files], files=files)
    (report,) = await eval_sets(_source(), github, "token", "main")
    assert (report.status, report.path) == ("found", "se.toml")
