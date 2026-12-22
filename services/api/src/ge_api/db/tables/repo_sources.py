"""GitHub repositories a user connected through the platform's GitHub App."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check
from ge_cli_core.human_review import MachineResultRole
from ge_cli_core.repo_manifest import DEFAULT_GATE_EVIDENCE, DEFAULT_MANIFEST_PATH
from ge_core.github_app import FULL_NAME_PATTERN

#: A `manifest_path` stays inside the repository; Postgres passes a null one.
MANIFEST_PATH_RELATIVE = (
    "char_length(manifest_path) BETWEEN 1 AND 255 AND manifest_path !~ '(^/|\\.\\.)'"
)


class GithubInstallationGrant(Base):
    """A user proved, through GitHub's own `/user/installations`, that they may use this
    App installation; the user's token was dropped once that was checked."""

    __tablename__ = "github_installation_grants"
    __table_args__ = (
        sa.CheckConstraint(
            "account_type IN ('User', 'Organization')", name="account_type_known"
        ),
        # A linked org lists its GitHub members by installation.
        sa.Index("ix_github_installation_grants_installation", "installation_id"),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    installation_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    account_login: Mapped[str] = mapped_column(sa.Text, nullable=False)
    account_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The user's GitHub id from `/user` at connect; ids, unlike logins, never move.
    github_user_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: The repositories GitHub listed for this user in the installation; an org member
    #: may not reach every repository the installation does.
    repository_ids: Mapped[list[int]] = mapped_column(
        sa.ARRAY(sa.BigInteger), nullable=False
    )
    verified_at: Mapped[datetime] = created_at()


class RepoSource(Base):
    """One repository a user connected; the platform reads it with a token minted per
    use for this installation and repository alone."""

    __tablename__ = "repo_sources"
    __table_args__ = (
        sa.UniqueConstraint("owner_id", "github_repo_id", name="one_per_owner"),
        sa.CheckConstraint(
            f"full_name ~ '{FULL_NAME_PATTERN}'", name="full_name_shape"
        ),
        sa.CheckConstraint(MANIFEST_PATH_RELATIVE, name="manifest_path_relative"),
        sa.Index("ix_repo_sources_owner_created", "owner_id", "created_at"),
        sa.Index("ix_repo_sources_github_repo", "github_repo_id"),
        sa.Index("ix_repo_sources_installation", "installation_id"),
    )

    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    installation_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    github_repo_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    full_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    default_branch: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The owner's GitHub id; every read first asks GitHub whether they still may.
    github_user_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    manifest_path: Mapped[str] = mapped_column(
        sa.Text,
        nullable=False,
        default=DEFAULT_MANIFEST_PATH,
        server_default=DEFAULT_MANIFEST_PATH,
    )
    #: The default branch's eval sets, written by its next read; None until then.
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True, deferred=True
    )
    #: The time an event made the snapshot stale; a read clears it only if unchanged.
    snapshot_stale_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True, server_default=sa.text("now()")
    )
    created_at: Mapped[datetime] = created_at()


class RepoImport(Base):
    """One import of a repository's committed eval tasks at its default branch's newest
    commit, read one task folder at a time by `RepoImportWorkflow`."""

    __tablename__ = "repo_imports"
    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('running', 'done', 'failed')", name="state_known"
        ),
        sa.CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_shape"),
        sa.CheckConstraint(MANIFEST_PATH_RELATIVE, name="manifest_path_relative"),
        sa.Index(
            "one_running_import_per_set",
            "source_id",
            "manifest_path",
            unique=True,
            postgresql_where=sa.text("state = 'running'"),
            postgresql_nulls_not_distinct=True,
        ),
        sa.Index("ix_repo_imports_source_created", "source_id", "created_at"),
    )

    import_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
        nullable=False,
    )
    commit_sha: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The eval set imported: its `se.toml`'s path. None for an import from before
    #: eval sets, until `resolve_legacy` names the set its folders came from.
    manifest_path: Mapped[str | None] = mapped_column(sa.Text)
    #: The gate result file each task folder carries, from `se.toml` at that commit.
    gate_evidence: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default=DEFAULT_GATE_EVIDENCE
    )
    #: Import-time manifest identity and defaults, separate from the Prompts cache.
    manifest_digest: Mapped[str | None] = mapped_column(sa.Text)
    review_settings: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    #: The `[scan] allow` globs in `se.toml` at that commit.
    allow_globs: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    state: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="running", server_default="running"
    )
    #: Why the import failed, when it did.
    reason: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class RepoImportTree(Base):
    """An import's commit tree and parsed `se.toml`, kept on the first Prompts read so
    later reads skip GitHub's tree calls; its own row, so import lists stay small."""

    __tablename__ = "repo_import_trees"
    __table_args__ = (
        sa.CheckConstraint("jsonb_typeof(tree) = 'array'", name="tree_array"),
        sa.CheckConstraint("jsonb_typeof(manifest) = 'object'", name="manifest_object"),
    )

    import_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("repo_imports.import_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: `[path, mode, kind, sha, size]` rows, stored whole and never queried into.
    tree: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = created_at()


class RepoBlobObject(Base):
    """A repository's git blob copied into CAS on first read; a blob sha names fixed
    bytes, so later Prompts reads stream the CAS copy instead of calling GitHub."""

    __tablename__ = "repo_blob_objects"
    __table_args__ = (
        sa.CheckConstraint("blob_sha ~ '^[0-9a-f]{40}$'", name="blob_sha_shape"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
        digest_check("digest"),
    )

    source_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
        primary_key=True,
    )
    blob_sha: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    created_at: Mapped[datetime] = created_at()


class RepoImportTask(Base):
    """One task folder of an import: the git tree it was read from and the private
    version it became, or why it did not."""

    __tablename__ = "repo_import_tasks"
    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('pending', 'done', 'failed')", name="state_known"
        ),
        sa.CheckConstraint(
            "state <> 'done' OR task_id IS NOT NULL", name="done_has_task"
        ),
    )

    import_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("repo_imports.import_id", ondelete="CASCADE"),
        primary_key=True,
    )
    path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: Git's hash of the folder; an unchanged folder reuses an earlier import's version.
    tree_sha: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="pending", server_default="pending"
    )
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id")
    )
    history_summary: Mapped[dict[str, int] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    review_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    #: Published presence flag; keeps full review_snapshot payloads in PostgreSQL.
    has_review_snapshot: Mapped[bool] = mapped_column(
        sa.Boolean,
        sa.Computed("review_snapshot IS NOT NULL", persisted=True),
        nullable=False,
    )
    machine_result_role: Mapped[MachineResultRole] = mapped_column(
        sa.Text, nullable=False, default="task_score", server_default="task_score"
    )
    trusted: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: Why the folder failed, or why its version was not trusted.
    reason: Mapped[str | None] = mapped_column(sa.Text)


class RepoBenchmark(Base):
    """A custom benchmark that holds its repository's current import, moved to each
    newer import as it finishes and back to an older one on request."""

    __tablename__ = "repo_benchmarks"
    __table_args__ = (
        sa.UniqueConstraint(
            "source_id",
            "manifest_path",
            name="one_per_set",
            postgresql_nulls_not_distinct=True,
        ),
        sa.CheckConstraint(MANIFEST_PATH_RELATIVE, name="manifest_path_relative"),
    )

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("repo_sources.source_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: The eval set this benchmark follows; None for a link from before eval sets.
    manifest_path: Mapped[str | None] = mapped_column(sa.Text)
    import_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("repo_imports.import_id")
    )
