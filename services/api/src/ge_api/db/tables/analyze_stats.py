"""Analyze board statistics, calculated when a run's scores change and stored; the page
reads these rows and calculates nothing."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class StoredBoard:
    """The columns every stored board row shares: the trials and runs it covers, so a
    read can check the viewer, and the id its parts (the page's document) carry."""

    #: Kept across refreshes, so a refresh rewrites only the parts that changed.
    board_id: Mapped[UUID] = mapped_column(
        sa.Uuid, unique=True, default=uuid4, server_default=sa.text("gen_random_uuid()")
    )
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    run_group_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    computed_at: Mapped[datetime] = created_at()


class StoredPage(StoredBoard):
    """A stored board row that also holds a whole leaderboard page, with what a viewer
    must see to read it and the score state of the tasks it covers."""

    #: The whole ranked page, usage summed; None until the row's first page refresh.
    page: Mapped[dict[str, Any] | None] = mapped_column(JSONB, deferred=True)
    #: The tasks the page names or compares: who may read it, and their score state.
    task_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: The runs the page names: a viewer gets the page only when they see all of them
    #: (on a benchmark, also no run the owner does not).
    named_run_group_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: Every trial the page's evidence carries, counted or not; `trial_ids` stays the
    #: board's counted set, so the board refuses no viewer for an uncounted sample.
    page_trial_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: Derived from what the page covers, so a refresh that changes the trials, runs or
    #: tasks it covers changes the id and leaves every viewer's allow list at once.
    page_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    #: `"<column>:asc|desc"` to the page's row indexes in that order, so a viewer sorts
    #: by choosing a list; None until the row's refresh after this column.
    page_orders: Mapped[dict[str, list[int]] | None] = mapped_column(
        JSONB, deferred=True
    )
    #: The scores the page covers have a change queued, or a failed projection.
    scores_updating: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    scores_stale: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())


class AnalyzeGroupStats(StoredPage, Base):
    """One leaderboard group partition's board document, as its benchmark owner sees
    the group; the page columns are deferred, as the board read never loads them."""

    __tablename__ = "analyze_group_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: The group's version partition; empty for a legacy group's current revision.
    partition_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str | None] = mapped_column(sa.Text)
    #: The group's index in the saved list; 0 is the group a read naming none returns.
    group_position: Mapped[int | None] = mapped_column(sa.Integer)
    #: The partition a read naming none returns.
    is_default: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    #: The group's entry in the groups summary, as the benchmark owner sees it.
    group_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, deferred=True)


class AnalyzeJudgeStats(StoredBoard, Base):
    """A benchmark's agreement between every two graders of a case across its groups,
    paired by the case the tasks name and by model, agent and effort."""

    __tablename__ = "analyze_judge_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )


class AnalyzeDatasetStats(StoredPage, Base):
    """A public dataset group's board and Standard page over its pool, keyed like a
    custom group's; the page columns are deferred, as a board read never loads them."""

    __tablename__ = "analyze_dataset_stats"
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey(
            "canonical_dataset_publications.dataset_id",
            ondelete="CASCADE",
            name="fk_analyze_dataset_stats_dataset",
        ),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    partition_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str | None] = mapped_column(sa.Text)


class AnalyzeDatasetJudgeStats(StoredBoard, Base):
    """A public dataset's agreement between every two graders of a case on its board."""

    __tablename__ = "analyze_dataset_judge_stats"
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey(
            "canonical_dataset_publications.dataset_id",
            ondelete="CASCADE",
            name="fk_analyze_dataset_judge_stats_dataset",
        ),
        primary_key=True,
    )


class StoredModelPage(StoredPage):
    """A saved model setup's stored row: its Model groups page and the board over its
    groups."""

    settings_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("leaderboard_model_settings.id", ondelete="CASCADE"),
        primary_key=True,
    )


class AnalyzeModelStats(StoredModelPage, Base):
    """A custom benchmark's model setup, as its benchmark owner sees the groups."""

    __tablename__ = "analyze_model_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"), index=True
    )


class ReaderPage:
    """Private evidence and the ordinary audience manifest used to score a page."""

    #: `{part: {digest, content}}`, the shape `restore_evidence` reads board parts in.
    evidence_parts: Mapped[dict[str, Any] | None] = mapped_column(JSONB, deferred=True)
    #: The readers' answer (manifest generation, base generation) the page was built on.
    reader_generation: Mapped[int | None] = mapped_column(sa.BigInteger)
    base_generation: Mapped[int | None] = mapped_column(sa.BigInteger)


class AnalyzeReaderGroupStats(ReaderPage, StoredPage, Base):
    """One partition of a benchmark's Standard group for its ordinary readers."""

    __tablename__ = "analyze_reader_group_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    partition_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str | None] = mapped_column(sa.Text)
    group_position: Mapped[int] = mapped_column(sa.Integer)
    is_default: Mapped[bool] = mapped_column(sa.Boolean)
    partition_count: Mapped[int] = mapped_column(sa.Integer)
    definition_digest: Mapped[str] = mapped_column(sa.Text)


# Review finding shown invalid (no request path reads this row, so its build is wasted):
# this PR only stores the readers' page (ADR-0056 decision 10); STA-880-M, stacked on
# it, serves the page, and a pass whose stamp still matches skips the build.
class AnalyzeReaderModelStats(ReaderPage, StoredModelPage, Base):
    """A benchmark model setup's page as its ordinary readers see it (ADR-0056); Zero
    does not publish it, so its evidence parts stay in the row, not in board parts."""

    __tablename__ = "analyze_reader_model_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"), index=True
    )
    #: The owner's setup page build it follows: a save or member change rebuilds it.
    owner_computed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )


class AnalyzeDatasetModelStats(StoredModelPage, Base):
    """A public dataset's model setup, shared or personal, as its preparer sees it."""

    __tablename__ = "analyze_dataset_model_stats"
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        index=True,
    )


class AnalyzeBoardPart(Base):
    """One part of a stored board's document (`services/analyze_parts.py`); a board
    row's delete trigger removes its parts, as `board_id` names a row in six tables."""

    __tablename__ = "analyze_board_parts"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    part: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    # Column `value`: Zero's bootstrap refuses publishing a column named content.
    content: Mapped[Any] = mapped_column("value", JSONB)
    #: A mark's gathered score changes: not in Zero's publication, as they name the
    #: configuration digests of runs a board's readers may not see.
    changes: Mapped[Any | None] = mapped_column(JSONB)


class AnalyzeBoardKey(Base):
    """One key a stored board carries: every account, operators, or the one account it
    is calculated for; an account reads its parts when its stored list holds one."""

    __tablename__ = "analyze_board_keys"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class PublicAnalyzeBoard(Base):
    """One signed-in grant and status for a Model or Standard board and its judge."""

    __tablename__ = "public_analyze_boards"
    __table_args__ = (
        sa.Index(
            "ix_public_analyze_selection",
            "benchmark_id",
            "settings_id",
            "group_id",
            "partition_id",
        ),
    )
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text)
    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid)
    settings_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    partition_id: Mapped[str | None] = mapped_column(sa.Text)
    is_default: Mapped[bool] = mapped_column(sa.Boolean)
    computed_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    judge_board_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    judge_computed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    status: Mapped[dict[str, Any]] = mapped_column(JSONB)


class PublicAnalyzeState(Base):
    """One non-grant outcome for a public board, published with no relation to parts."""

    __tablename__ = "public_analyze_states"
    __table_args__ = (
        sa.Index(
            "ix_public_analyze_state_selection",
            "benchmark_id",
            "settings_id",
            "group_id",
            "partition_id",
        ),
    )
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text)
    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid)
    settings_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    partition_id: Mapped[str | None] = mapped_column(sa.Text)
    is_default: Mapped[bool] = mapped_column(sa.Boolean)
    waiting: Mapped[bool] = mapped_column(sa.Boolean)


class AnalyzeBoardGrant(Base):
    """One authorized audience grant and status for a main board and its judge."""

    __tablename__ = "analyze_board_grants"
    __table_args__ = (
        sa.Index(
            "ix_analyze_board_grants_selection",
            "owner_kind",
            "owner_id",
            "settings_id",
            "group_id",
            "partition_id",
            "priority",
            "key",
        ),
    )
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    priority: Mapped[int] = mapped_column(sa.SmallInteger)
    owner_kind: Mapped[str] = mapped_column(sa.Text)
    owner_id: Mapped[UUID] = mapped_column(sa.Uuid)
    settings_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    partition_id: Mapped[str | None] = mapped_column(sa.Text)
    is_default: Mapped[bool] = mapped_column(sa.Boolean)
    computed_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    judge_board_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    judge_computed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    status: Mapped[dict[str, Any]] = mapped_column(JSONB)


class AnalyzeBoardState(Base):
    """One non-grant outcome for an authorized audience, with no relation to parts."""

    __tablename__ = "analyze_board_states"
    __table_args__ = (
        sa.Index(
            "ix_analyze_board_states_selection",
            "owner_kind",
            "owner_id",
            "settings_id",
            "group_id",
            "partition_id",
            "priority",
            "key",
        ),
    )
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    priority: Mapped[int] = mapped_column(sa.SmallInteger)
    owner_kind: Mapped[str] = mapped_column(sa.Text)
    owner_id: Mapped[UUID] = mapped_column(sa.Uuid)
    settings_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    partition_id: Mapped[str | None] = mapped_column(sa.Text)
    is_default: Mapped[bool] = mapped_column(sa.Boolean)
    waiting: Mapped[bool] = mapped_column(sa.Boolean)


class PublicAnalyzeAsk(Base):
    """The last outstanding input change for a shared main board, including removal."""

    __tablename__ = "public_analyze_asks"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    generation: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity())


class PublicAnalyzeAccess(Base):
    """A number per board that moves with each new ask, and with each change that may
    take the answer away or rebuilds the board; a row outlives its ask and its board."""

    # Review finding (rows are never deleted) shown invalid: board ids are random, so a
    # kept row never meets a new board, and a foreign key would lock the boards.
    __tablename__ = "public_analyze_access"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    access: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity())


class PublicAnalyzeInput(Base):
    """Private source-to-board watches for a public selection, including denied."""

    __tablename__ = "public_analyze_inputs"
    __table_args__ = (sa.Index("ix_public_analyze_inputs_board", "board_id"),)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class PublicAnalyzePending(Base):
    """Distinct source ids touched in this transaction, drained in pass five."""

    __tablename__ = "public_analyze_pending"
    txid: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    withdraw: Mapped[bool] = mapped_column(sa.Boolean, primary_key=True)


class PublicAnalyzeRebuild(Base):
    """Distinct stored-board ids a rebuild touched in this transaction, drained in
    pass five, which leaves their boards waiting."""

    __tablename__ = "public_analyze_rebuilds"
    txid: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class PublicAnalyzeArchive(Base):
    """Distinct benchmark ids whose `archived_at` changed in this transaction,
    drained in pass five for selective withdrawal."""

    __tablename__ = "public_analyze_archives"
    txid: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class PublicAnalyzeMarker(Base):
    """Defer the public grant lock until earlier projections have settled."""

    __tablename__ = "public_analyze_markers"
    txid: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    stage: Mapped[int] = mapped_column(sa.SmallInteger, primary_key=True)


class AnalyzeReaderPageGrant(Base):
    """A direct share's selection of a versioned ordinary-reader page."""

    __tablename__ = "analyze_reader_page_grants"
    __table_args__ = (
        sa.Index(
            "ix_analyze_reader_page_grants_selection",
            "benchmark_id",
            "settings_id",
            "group_id",
            "partition_id",
        ),
    )
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    page_id: Mapped[UUID] = mapped_column(sa.Uuid)
    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid)
    settings_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    partition_id: Mapped[str | None] = mapped_column(sa.Text)
    is_default: Mapped[bool] = mapped_column(sa.Boolean)
    group_position: Mapped[int | None] = mapped_column(sa.Integer)
    updating: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())


class AnalyzeReaderPageInput(Base):
    """One private dependency of a granted or withheld reader page."""

    __tablename__ = "analyze_reader_page_inputs"
    __table_args__ = (sa.Index("ix_analyze_reader_page_inputs_board", "board_id"),)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class AnalyzeReaderPageAsk(Base):
    """The latest request to reconsider a reader page's grant."""

    __tablename__ = "analyze_reader_page_asks"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    generation: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity())


class AnalyzePageKey(Base):
    """One key a stored leaderboard page carries, by its board and page version; an
    account reads the page and its evidence when its stored list holds one."""

    __tablename__ = "analyze_page_keys"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    page_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class AnalyzePageKeyAsk(Base):
    """A board, benchmark, task or account whose commit changed what page keys rest on
    without the key lock; the worker finds its boards and keys them under that lock."""

    __tablename__ = "analyze_page_key_asks"
    __table_args__ = (
        sa.CheckConstraint(
            "num_nonnulls(board_id, benchmark_id, task_id, user_id) = 1",
            name="one_scope",
        ),
    )
    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    board_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    benchmark_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: An account whose stored list (`users.permissions`) changed, written by a trigger.
    user_id: Mapped[str | None] = mapped_column(sa.Text)


class AnalyzeBoardConfig(Base):
    """One configuration (or model group) of a stored board: the digests it admits and
    its own round state. Rows go with the board row, by the trigger that drops parts."""

    __tablename__ = "analyze_board_configs"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: The row's stable id: its configuration id, or `group:<hex>` for a model group.
    config_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digests: Mapped[list[str]] = mapped_column(ARRAY(sa.Text))
    complete: Mapped[bool] = mapped_column(sa.Boolean)
    compared: Mapped[bool] = mapped_column(sa.Boolean)
    covered_tasks: Mapped[int] = mapped_column(sa.Integer)
    task_count: Mapped[int] = mapped_column(sa.Integer)
    computed_at: Mapped[datetime] = created_at()


class AnalyzeBoardTrial(Base):
    """A trial a board counts for one configuration: a leaderboard sample, or an errored
    attempt the outcome tables count (`attempt`), with the run and job it came from."""

    __tablename__ = "analyze_board_trials"
    __table_args__ = (
        sa.Index("ix_analyze_board_trials_task", "board_id", "task_org", "task_name"),
        sa.Index("ix_analyze_board_trials_trial", "trial_id"),
    )
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    config_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    trial_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), primary_key=True
    )
    task_org: Mapped[str] = mapped_column(sa.Text)
    task_name: Mapped[str] = mapped_column(sa.Text)
    run_group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    attempt: Mapped[bool] = mapped_column(sa.Boolean)


class AnalyzeBoardCell(Base):
    """One configuration's figures on one task for one measure, over its counted trials,
    before the board's grader-key rule; the columns the board's cells carry."""

    __tablename__ = "analyze_board_cells"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    config_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: `org/name`, as the board's cells name a task.
    task: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    n: Mapped[int] = mapped_column(sa.Integer)
    mean: Mapped[float | None] = mapped_column(sa.Float)
    sd: Mapped[float | None] = mapped_column(sa.Float)
    lo: Mapped[float | None] = mapped_column(sa.Float)
    hi: Mapped[float | None] = mapped_column(sa.Float)
