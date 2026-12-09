"""Unit tests for the fake session that answers each statement by what it selects."""

from __future__ import annotations

import operator
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result
from selected_reads_support import Reads, passes, selected_rows
from sqlalchemy.orm import aliased
from sqlalchemy.orm.evaluator import UnevaluatableError

from ge_api.db.base import uuid_array
from ge_api.db.tables import Campaign, CampaignTask, CustomBenchmark
from ge_api.db.tables.docs import DocPage, DocPublication, DocRevision

GUIDE, OTHER = UUID(int=1), UUID(int=2)
DRAFT, LIVE, LONE = UUID(int=11), UUID(int=12), UUID(int=13)
#: A guide whose draft is newer than its live revision, and a page only drafted.
STORED = [
    DocPage(id=GUIDE, revision_id=DRAFT, published_revision_id=LIVE),
    DocPage(id=OTHER, revision_id=LONE),
    DocRevision(id=LIVE, page_id=GUIDE, slug="old", position=1),
    DocRevision(id=DRAFT, page_id=GUIDE, slug="new", position=2),
    DocRevision(id=LONE, page_id=OTHER, slug="lone", position=2, parent_id=GUIDE),
    DocPublication(revision_id=LIVE, created_by="u-1"),
]
DRAFTS = sa.select(DocRevision.slug, DocRevision.page_id).join(
    DocPage, DocPage.revision_id == DocRevision.id
)
PUBLISHED = sa.select(DocRevision.slug, DocRevision.page_id).join(
    DocPublication, DocPublication.revision_id == DocRevision.id
)


@pytest.mark.parametrize("queued", [list, Result])
async def test_a_queued_row_of_the_wrong_entity_fails_however_it_is_queued(
    queued: Callable[[list[Any]], Any],
) -> None:
    """A row holding another table's entity fails the answer's type check, whether the
    test queues it as rows or as a `Result` carrying a rowcount."""
    session = Reads({("Campaign",): [queued([(CampaignTask(),)])]})

    with pytest.raises(AssertionError):
        await session.execute(sa.select(Campaign))


async def test_a_flush_keys_each_new_row_only_as_its_insert_would() -> None:
    """A flush gives an unset UUID key its column default's new id, whatever the table;
    a key with no default stays unset, and a key already set is kept."""
    kept = uuid4()
    campaign, benchmark, named = Campaign(), CustomBenchmark(), CustomBenchmark()
    task = CampaignTask()
    named.benchmark_id = kept
    session = Reads({})
    session.add_all([campaign, benchmark, named, task])

    await session.flush()

    assert isinstance(campaign.campaign_id, UUID)
    assert isinstance(benchmark.benchmark_id, UUID)
    assert named.benchmark_id == kept
    assert task.campaign_id is None
    assert task.task_id is None


async def test_a_scalar_read_takes_its_keyed_answer_before_the_shared_queue() -> None:
    """A `scalar` or `scalars` read gets the answer queued for what it selects, and a
    read with no keyed answer falls back to the base session's queue."""
    task, other = uuid4(), 3
    session = Reads(
        {("status",): ["open"], ("task_id",): [[task]]},
        scalar=["shared"],
        scalars=[[other]],
    )

    assert await session.scalar(sa.select(Campaign.status)) == "open"
    assert await session.scalar(sa.select(Campaign.harness)) == "shared"
    assert list(await session.scalars(sa.select(CampaignTask.task_id))) == [task]
    assert list(await session.scalars(sa.select(CampaignTask.ordinal))) == [other]


async def test_a_keyed_scalar_of_the_wrong_entity_fails() -> None:
    """A keyed `scalar` answer holding another table's entity fails the type check."""
    session = Reads({("Campaign",): [CampaignTask()]})

    with pytest.raises(AssertionError):
        await session.scalar(sa.select(Campaign))


async def test_keyed_scalars_of_the_wrong_entity_fail() -> None:
    """A keyed `scalars` answer cannot hold another table's entity."""
    session = Reads({("Campaign",): [[CampaignTask()]]})

    with pytest.raises(AssertionError):
        await session.scalars(sa.select(Campaign))


async def test_keyed_scalars_accept_matching_entities() -> None:
    """A keyed `scalars` read returns matching entities in their queued order."""
    first, second = Mock(spec=Campaign), Mock(spec=Campaign)
    session = Reads({("Campaign",): [[first, second]]})

    assert list(await session.scalars(sa.select(Campaign))) == [first, second]


def test_passes_reads_an_any_filter_from_its_list_and_the_rest_by_evaluation() -> None:
    """A row passes only when its id is in the bound `ANY` list and every other
    condition holds, a NULL comparison failing as SQL's would."""
    listed, other = uuid4(), uuid4()
    statement = sa.select(Campaign.campaign_id).where(
        Campaign.campaign_id == sa.any_(uuid_array([listed])),
        Campaign.status == "complete",
        Campaign.published_at.is_(None),
    )

    assert passes(Campaign(campaign_id=listed, status="complete"), statement)
    assert not passes(Campaign(campaign_id=other, status="complete"), statement)
    assert not passes(Campaign(campaign_id=listed, status="open"), statement)
    assert not passes(
        Campaign(
            campaign_id=listed,
            status="complete",
            published_at=datetime(2026, 12, 8, tzinfo=UTC),
        ),
        statement,
    )
    assert not passes(
        Campaign(campaign_id=listed, status=None),
        sa.select(Campaign).where(Campaign.status != "open"),
    )


@pytest.mark.parametrize(
    ("compare", "aggregate"),
    [(operator.ne, sa.any_), (operator.eq, sa.all_), (operator.ne, sa.all_)],
    ids=["!= ANY", "= ALL", "!= ALL"],
)
def test_passes_fails_on_any_list_comparison_but_equal_any(
    compare: Callable[[Any, Any], Any], aggregate: Callable[[Any], Any]
) -> None:
    """Only `= ANY(array)` reads as membership of its list: another operator or `ALL`
    fails the test instead of passing rows by membership, listed or not."""
    listed = uuid4()
    statement = sa.select(Campaign).where(
        compare(Campaign.campaign_id, aggregate(uuid_array([listed])))
    )

    for row in (Campaign(campaign_id=listed), Campaign(campaign_id=uuid4())):
        with pytest.raises(AssertionError, match="= ANY"):
            passes(row, statement)


def test_passes_judges_each_condition_on_the_joined_row_that_owns_it() -> None:
    """A joined pair passes by each table's own columns, though both name one `id`,
    and a condition on a table the pair does not hold raises."""
    page, revision = STORED[0], STORED[2]
    both = sa.select(DocPage).where(DocPage.id == GUIDE, DocRevision.id == LIVE)
    swapped = sa.select(DocPage).where(DocPage.id == LIVE, DocRevision.id == GUIDE)

    assert passes((page, revision), both)
    assert not passes((page, revision), swapped)
    with pytest.raises(UnevaluatableError):
        passes(page, both)


def test_passes_raises_on_two_rows_of_one_table() -> None:
    """Nothing says which of the two a column reads, so neither is judged."""
    with pytest.raises(UnevaluatableError):
        passes((STORED[2], STORED[3]), sa.select(DocRevision))


@pytest.mark.parametrize(
    ("condition", "kept"),
    [
        (sa.or_(DocRevision.slug == "old", DocRevision.slug == "lone"), [LIVE, LONE]),
        (
            (DocRevision.position == 2)
            & sa.or_(DocRevision.slug == "old", DocRevision.page_id == OTHER),
            [LONE],
        ),
        (DocRevision.parent_id.is_not_distinct_from(None), [LIVE, DRAFT]),
        (DocRevision.parent_id.is_not_distinct_from(GUIDE), [LONE]),
        (DocRevision.parent_id.is_distinct_from(GUIDE), [LIVE, DRAFT]),
        (DocRevision.parent_id != OTHER, [LONE]),
        (sa.func.lower(DocRevision.slug) == sa.func.lower("OLD"), [LIVE]),
        (
            sa.not_((DocRevision.parent_id == OTHER) & (DocRevision.position == 2)),
            [LIVE, LONE],
        ),
        (DocRevision.id.not_in([LIVE]), [DRAFT, LONE]),
        (DocRevision.id.not_in([LIVE, None]), []),
        (DocRevision.id.in_([LIVE, None]), [LIVE]),
        (DocRevision.parent_id.not_in([]), [LIVE, DRAFT, LONE]),
    ],
)
def test_a_filter_keeps_the_rows_sql_would(condition: Any, kept: list[UUID]) -> None:
    """AND and OR groups, null-safe equality, `lower()`, and NULL in a comparison, a
    negated group or a list."""
    rows = selected_rows(sa.select(DocRevision.id).where(condition), STORED)

    assert rows == [(revision_id,) for revision_id in kept]


def test_now_is_the_clock_a_test_sets_and_unreadable_without_one() -> None:
    """Clock arithmetic reads the given time, and a test that gives none fails."""
    moment = datetime(2026, 12, 8, tzinfo=UTC)
    page = DocPage(id=GUIDE, updated_at=moment - timedelta(hours=2))
    recent = sa.select(DocPage).where(
        DocPage.updated_at > sa.func.now() - timedelta(hours=1)
    )

    assert not passes(page, recent, now=moment)
    assert passes(page, recent, now=moment - timedelta(hours=2))
    with pytest.raises(UnevaluatableError):
        passes(page, recent)


@pytest.mark.parametrize(
    ("pointer", "slugs"),
    [
        (DocPage.revision_id, ["new", "lone"]),
        (DocPage.published_revision_id, ["old"]),
        (DocPage.id, []),
    ],
)
def test_a_join_pairs_rows_by_its_own_condition(pointer: Any, slugs: list[str]) -> None:
    """The join column decides which rows meet, so a wrong one selects others."""
    statement = (
        sa.select(DocPage, DocRevision.slug)
        .join(DocRevision, DocRevision.id == pointer)
        .order_by(DocPage.id)
    )

    rows = selected_rows(statement, STORED)

    assert [slug for _page, slug in rows] == slugs
    assert all(type(page) is DocPage for page, _slug in rows)


def test_a_table_joined_twice_keeps_its_two_rows_apart() -> None:
    """An alias reads its own row: a page's live slug beside another it has had."""
    earlier = aliased(DocRevision)
    statement = (
        sa.select(DocRevision.slug, earlier.slug, earlier)
        .join(DocPage, DocPage.published_revision_id == DocRevision.id)
        .join(earlier, earlier.page_id == DocPage.id)
        .where(earlier.slug == "new")
    )

    assert selected_rows(statement, STORED) == [("old", "new", STORED[3])]


def test_a_union_holds_every_branch_and_each_row_once() -> None:
    """A row either branch selects is there, and one both select is there once."""
    drafts = {("new", GUIDE), ("lone", OTHER)}

    assert set(selected_rows(DRAFTS.union(PUBLISHED), STORED)) == {
        *drafts,
        ("old", GUIDE),
    }
    assert sorted(selected_rows(DRAFTS.union(DRAFTS), STORED)) == sorted(drafts)
    assert len(selected_rows(DRAFTS.union_all(DRAFTS), STORED)) == 4


def test_a_union_of_list_columns_holds_each_list_once() -> None:
    """An array column's lists, which Python cannot hash, are still told apart."""
    keys = sa.select(CustomBenchmark.domain_keys)
    stored = [CustomBenchmark(domain_keys=[key]) for key in "aba"]

    assert selected_rows(keys.union(keys), stored) == [(["a"],), (["b"],)]


def test_a_count_counts_the_rows_its_source_selects() -> None:
    """A count over a filtered table or a joined subquery is that read's row count."""
    count = sa.select(sa.func.count())

    assert selected_rows(
        count.select_from(DocRevision).where(DocRevision.page_id == GUIDE), STORED
    ) == [(2,)]
    assert selected_rows(count.select_from(DRAFTS.subquery()), STORED) == [(2,)]
    assert selected_rows(count.select_from(DocRevision), []) == [(0,)]
    assert selected_rows(count.select_from(DocRevision).offset(1), STORED) == []


@pytest.mark.parametrize(
    ("order", "kept"),
    [
        ((DocRevision.position.desc(), DocRevision.slug), [LONE, DRAFT, LIVE]),
        ((DocRevision.parent_id, DocRevision.slug), [LONE, DRAFT, LIVE]),
        ((DocRevision.parent_id.desc(), DocRevision.slug), [DRAFT, LIVE, LONE]),
        (
            (DocRevision.parent_id.nulls_first(), DocRevision.slug.asc()),
            [DRAFT, LIVE, LONE],
        ),
        (
            (DocRevision.parent_id.desc().nulls_last(), DocRevision.slug),
            [LONE, DRAFT, LIVE],
        ),
    ],
)
def test_rows_come_in_the_statements_order_and_window(
    order: tuple[Any, ...], kept: list[UUID]
) -> None:
    """Each order column in turn, NULLs where PostgreSQL puts them, then the window."""
    statement = sa.select(DocRevision.id).order_by(*order)

    assert selected_rows(statement, STORED) == [(key,) for key in kept]
    assert selected_rows(statement.offset(1).limit(1), STORED) == [(kept[1],)]
    assert selected_rows(statement.limit(0), STORED) == []


@pytest.mark.parametrize("stored", [STORED, []], ids=["rows", "no rows"])
@pytest.mark.parametrize(
    "statement",
    [
        sa.select(DocRevision.slug).where(DocPage.id == GUIDE),
        sa.select(DocRevision, DocPage),
        sa.select(DocRevision).outerjoin(
            DocPage, DocPage.revision_id == DocRevision.id
        ),
        sa.select(DocRevision.page_id).distinct(),
        sa.select(DocRevision.page_id).group_by(DocRevision.page_id),
        sa.select(DocRevision.page_id).having(DocRevision.position == 2),
        sa.select(DocRevision).where(sa.func.upper(DocRevision.slug) == "OLD"),
        sa.select(DocRevision).where(
            sa.exists().where(DocPage.revision_id == DocRevision.id)
        ),
        sa.select(DocRevision).where(
            sa.tuple_(DocRevision.parent_id, DocRevision.position).not_in([(GUIDE, 99)])
        ),
        sa.select(sa.func.count(DocRevision.parent_id)),
        sa.select(sa.func.max(DocRevision.position)),
        sa.select(DRAFTS.subquery().c.slug),
        sa.select(DRAFTS.cte().c.slug),
        DRAFTS.union(PUBLISHED).limit(1),
        DRAFTS.union(PUBLISHED).fetch(1),
        DRAFTS.union(PUBLISHED).order_by("slug"),
        DRAFTS.intersect(PUBLISHED),
        sa.select(sa.func.now()),
    ],
    ids=[
        "a filter on an unjoined table",
        "two unjoined tables",
        "outer join",
        "distinct",
        "group by",
        "having",
        "unknown function",
        "exists",
        "tuple comparison",
        "count of a column",
        "another aggregate",
        "subquery column",
        "cte",
        "union window",
        "union fetch",
        "union order",
        "intersect",
        "no table",
    ],
)
def test_a_statement_it_cannot_judge_raises(statement: Any, stored: list[Any]) -> None:
    """Anything it cannot answer as the database would fails, stored rows or none."""
    with pytest.raises(UnevaluatableError):
        selected_rows(statement, stored)
