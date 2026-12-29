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
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import aliased
from sqlalchemy.orm.evaluator import UnevaluatableError

from ge_api.db.base import uuid_array
from ge_api.db.tables import AnalyzeGroupStats, Campaign, CampaignTask, CustomBenchmark
from ge_api.db.tables.docs import (
    DocComment,
    DocPage,
    DocProposal,
    DocPublication,
    DocRevision,
)
from ge_api.services.docs_collections import json_text_bytes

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
        (DocRevision.slug.icontains("L", autoescape=True), [LIVE, LONE]),
        (DocRevision.slug.icontains("l_", autoescape=True), []),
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
    """AND and OR groups, null-safe equality, `lower()`, text in any case with no
    wildcard, and NULL in a comparison, a negated group or a list."""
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


def test_json_array_indexes_read_from_either_end_of_a_stored_page() -> None:
    """Read nested fields by signed index and return NULL for absent array entries."""
    page = AnalyzeGroupStats(
        page={"items": [{"configuration_id": "first"}, {"configuration_id": "last"}]}
    )
    items = AnalyzeGroupStats.page["items"]
    statement = sa.select(
        items[0]["configuration_id"],
        items[1]["configuration_id"],
        items[-1]["configuration_id"],
        items[-2]["configuration_id"],
        items[2],
        items[-3],
        items[0]["missing"],
    )

    assert selected_rows(statement, [page]) == [
        ("first", "last", "last", "first", None, None, None)
    ]
    assert selected_rows(statement, [AnalyzeGroupStats(page=None)]) == [(None,) * 7]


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


def test_octet_length_and_json_text_bytes_match_postgresql_utf8_bytes() -> None:
    """`octet_length`, `to_json(text)::text`, `coalesce` and summed terms match
    PostgreSQL UTF-8 byte counts and strict NULL propagation."""
    comment_id, proposal_id = uuid4(), uuid4()
    text_with_escapes = 'Fred said "Hi."\n\t\r\b\f\\\x01/josé 😀'
    comment = DocComment(
        id=comment_id,
        page_id=GUIDE,
        revision_id=LIVE,
        body=text_with_escapes,
        original_text="",
        quote=None,
        block_id="intro",
        author_id="u-1",
        author_name=None,
    )
    proposal = DocProposal(
        id=proposal_id,
        kind="new_page",
        blocks='[{"id":"a","text":"josé 😀"}]',
        title="Café",
        slug="cafe",
        status="pending",
        author_id="u-1",
        author_name=None,
        decision_note=None,
        decided_by=None,
        decided_by_name=None,
    )

    assert selected_rows(
        sa.select(
            sa.func.octet_length(DocComment.body),
            sa.func.octet_length(DocComment.original_text),
            sa.func.octet_length(DocComment.quote),
            sa.func.to_json(DocComment.quote),
            sa.cast(sa.func.to_json(DocComment.body), sa.Text),
            sa.func.coalesce(sa.func.octet_length(DocComment.original_text), 4),
            sa.func.coalesce(
                sa.func.octet_length(
                    sa.cast(sa.func.to_json(DocComment.quote), sa.Text)
                ),
                99,
            ),
            sa.func.coalesce(DocComment.quote, sa.null(), "fallback"),
            sa.func.coalesce(DocComment.quote, DocComment.author_name),
        ),
        [comment],
    ) == [
        (
            len(text_with_escapes.encode("utf-8")),
            0,
            None,
            None,
            r'"Fred said \"Hi.\"\n\t\r\b\f\\\u0001/josé 😀"',
            0,
            99,
            "fallback",
            None,
        )
    ]

    expected_comment_bytes = (
        1024
        + len(b'""')
        + 4
        + len(r'"Fred said \"Hi.\"\n\t\r\b\f\\\u0001/josé 😀"'.encode())
        + len(b'"intro"')
        + len(b'"u-1"')
        + 4
    )
    assert selected_rows(
        sa.select(
            DocComment.id,
            json_text_bytes(
                DocComment.original_text,
                DocComment.quote,
                DocComment.body,
                DocComment.block_id,
                DocComment.author_id,
                DocComment.author_name,
            ),
        ),
        [comment],
    ) == [(comment_id, expected_comment_bytes)]

    expected_proposal_bytes = (
        len(proposal.blocks.encode("utf-8"))
        + 1024
        + len('"Café"'.encode())
        + len(b'"cafe"')
        + len(b'"new_page"')
        + len(b'"pending"')
        + len(b'"u-1"')
        + 4 * 4
    )
    assert selected_rows(
        sa.select(
            DocProposal.id,
            sa.func.octet_length(DocProposal.blocks)
            + json_text_bytes(
                DocProposal.title,
                DocProposal.slug,
                DocProposal.kind,
                DocProposal.status,
                DocProposal.author_id,
                DocProposal.author_name,
                DocProposal.decision_note,
                DocProposal.decided_by,
                DocProposal.decided_by_name,
            ),
        ),
        [proposal],
    ) == [(proposal_id, expected_proposal_bytes)]
    assert selected_rows(
        sa.select(
            sa.literal(1) + sa.func.octet_length(DocComment.quote) + sa.literal(2)
        ),
        [comment],
    ) == [(None,)]


def test_correlated_exists_and_not_exists_follow_sql_three_valued_logic() -> None:
    """Correlated single-table EXISTS and NOT EXISTS evaluate over stored rows,
    always returning bool (never NULL), including empty tables and self-aliases."""
    draft_exists = sa.exists().where(DocPage.revision_id == DocRevision.id)
    assert selected_rows(
        sa.select(DocRevision.id).where(draft_exists).order_by(DocRevision.id), STORED
    ) == [(DRAFT,), (LONE,)]
    assert selected_rows(sa.select(DocRevision.id).where(~draft_exists), STORED) == [
        (LIVE,)
    ]
    assert selected_rows(
        sa.select(DocRevision.id).where(sa.not_(draft_exists)), STORED
    ) == [(LIVE,)]

    for variant in (
        sa.exists(sa.select(1).where(DocPage.revision_id == DocRevision.id)),
        sa.exists(
            sa.select(sa.literal(1)).where(DocPage.revision_id == DocRevision.id)
        ),
        sa.exists(sa.select(DocPage.id).where(DocPage.revision_id == DocRevision.id)),
        sa.exists(sa.select(DocPage).where(DocPage.revision_id == DocRevision.id)),
        draft_exists.correlate(DocRevision),
        draft_exists.correlate_except(DocPage),
    ):
        assert selected_rows(
            sa.select(DocRevision.id).where(variant).order_by(DocRevision.id), STORED
        ) == [(DRAFT,), (LONE,)]

    pub_exists = sa.exists().where(
        DocPublication.revision_id == DocPage.published_revision_id
    )
    projected = selected_rows(
        sa.select(DocPage.id, pub_exists).order_by(DocPage.id), STORED
    )
    assert projected == [(GUIDE, True), (OTHER, False)]
    assert projected[1][1] is False
    assert selected_rows(sa.select(DocPage.id).where(~pub_exists), STORED) == [(OTHER,)]
    assert selected_rows(
        sa.select(DocPage.id)
        .where(
            sa.or_(
                DocPage.published_revision_id == LIVE,
                sa.exists().where(DocRevision.id == DocPage.revision_id),
            )
        )
        .order_by(DocPage.id),
        STORED,
    ) == [(GUIDE,), (OTHER,)]

    revisions_only = [row for row in STORED if isinstance(row, DocRevision)]
    pub_for_rev = sa.exists().where(DocPublication.revision_id == DocRevision.id)
    assert (
        selected_rows(sa.select(DocRevision.id).where(pub_for_rev), revisions_only)
        == []
    )
    assert selected_rows(
        sa.select(DocRevision.id).where(~pub_for_rev).order_by(DocRevision.id),
        revisions_only,
    ) == [(DRAFT,), (LIVE,), (LONE,)]

    assert selected_rows(
        sa.select(DocRevision.id)
        .where(sa.or_(pub_for_rev, draft_exists))
        .order_by(DocRevision.id),
        STORED,
    ) == [(DRAFT,), (LIVE,), (LONE,)]

    sibling = aliased(DocRevision)
    assert selected_rows(
        sa.select(DocRevision.id)
        .where(
            sa.exists().where(
                sibling.page_id == DocRevision.page_id, sibling.id != DocRevision.id
            )
        )
        .order_by(DocRevision.id),
        STORED,
    ) == [(DRAFT,), (LIVE,)]

    pub_comment = DocComment(
        id=uuid4(),
        page_id=GUIDE,
        revision_id=LIVE,
        body="published",
        public=True,
        author_id="u-1",
    )
    draft_comment = DocComment(
        id=uuid4(),
        page_id=GUIDE,
        revision_id=DRAFT,
        body="unpub",
        public=True,
        author_id="u-1",
    )
    listed = (
        sa.select(DocComment, DocPage.published_revision_id)
        .join(DocPage, DocPage.id == DocComment.page_id)
        .where(
            DocPage.published_revision_id.is_not(None),
            DocComment.public.is_(True),
            sa.exists().where(DocPublication.revision_id == DocComment.revision_id),
        )
    )
    assert selected_rows(
        sa.select(sa.func.count()).select_from(listed.subquery()),
        [*STORED, pub_comment, draft_comment],
    ) == [(1,)]


def test_exists_over_two_tables_needs_a_row_of_each_that_match() -> None:
    """A draft whose page is published: the page and its publication are both found."""
    published = sa.exists().where(
        DocPage.revision_id == DocRevision.id,
        DocPublication.revision_id == DocPage.published_revision_id,
    )
    ids = sa.select(DocRevision.id).order_by(DocRevision.id)
    assert selected_rows(ids.where(published), STORED) == [(DRAFT,)]
    assert selected_rows(ids.where(~published), STORED) == [(LIVE,), (LONE,)]
    unpublished = [row for row in STORED if not isinstance(row, DocPublication)]
    assert selected_rows(ids.where(published), unpublished) == []


def test_passes_refuses_exists() -> None:
    """`passes` holds no stored table rows, so even a correlated EXISTS raises."""
    statement = sa.select(DocRevision).where(
        sa.exists().where(DocPage.revision_id == DocRevision.id)
    )

    with pytest.raises(UnevaluatableError):
        passes(STORED[2], statement)


def test_distinct_on_keeps_the_first_row_of_each_key_in_the_order_asked() -> None:
    """Each page's newest revision; a limit counts after the rest are dropped."""
    each = sa.select(DocRevision.slug).distinct(DocRevision.page_id)
    page = DocRevision.page_id
    newest = each.order_by(page, DocRevision.position.desc())
    last = each.order_by(page.desc(), DocRevision.position).limit(1)

    assert selected_rows(newest, STORED) == [("new",), ("lone",)]
    assert selected_rows(last, STORED) == [("lone",)]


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
        sa.select(DocRevision).distinct(DocRevision.page_id),
        sa.select(DocRevision)
        .distinct(DocRevision.page_id)
        .order_by(DocRevision.position, DocRevision.page_id),
        sa.select(DocRevision.page_id).group_by(DocRevision.page_id),
        sa.select(DocRevision.page_id).having(DocRevision.position == 2),
        sa.select(DocRevision).where(sa.func.upper(DocRevision.slug) == "OLD"),
        sa.select(DocRevision).where(DocRevision.slug.icontains("l_")),
        sa.select(DocRevision).where(sa.exists().where(DocPage.id == GUIDE)),
        sa.select(DocRevision).where(
            sa.exists().where(DocPage.revision_id == DocRevision.id).correlate(None)
        ),
        sa.select(DocRevision).where(
            sa.exists().where(DocPage.revision_id == DocRevision.id).correlate(DocPage)
        ),
        sa.select(DocRevision).where(
            sa.exists()
            .where(DocPage.revision_id == DocRevision.id)
            .correlate_except(DocRevision)
        ),
        sa.select(DocRevision).where(sa.exists(sa.select(DocPage.id))),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(DocRevision.id)
                .select_from(DocPage)
                .where(DocPage.id == GUIDE)
            )
        ),
        sa.select(DocRevision).where(sa.exists().where(DocRevision.slug == "old")),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1)
                .select_from(DocPage)
                .join(
                    DocPublication,
                    DocPublication.revision_id == DocPage.published_revision_id,
                )
                .where(DocPage.revision_id == DocRevision.id)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(sa.func.count()).where(DocPage.revision_id == DocRevision.id)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(sa.func.max(DocPage.id)).where(
                    DocPage.revision_id == DocRevision.id
                )
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(sa.literal_column("count(*)")).where(
                    DocPage.revision_id == DocRevision.id
                )
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1).distinct().where(DocPage.revision_id == DocRevision.id)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1)
                .where(DocPage.revision_id == DocRevision.id)
                .group_by(DocPage.id)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1)
                .where(DocPage.revision_id == DocRevision.id)
                .having(DocPage.id == GUIDE)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1).where(DocPage.revision_id == DocRevision.id).limit(1)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1).where(DocPage.revision_id == DocRevision.id).offset(1)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1).where(DocPage.revision_id == DocRevision.id).fetch(1)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1)
                .where(DocPage.revision_id == DocRevision.id)
                .order_by(DocPage.id)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1)
                .where(DocPage.revision_id == DocRevision.id)
                .add_cte(sa.select(DocPage.id).cte())
            )
        ),
        sa.select(DocRevision).where(
            sa.exists().where(
                DocPage.revision_id == DocRevision.id,
                sa.exists().where(
                    DocPublication.revision_id == DocPage.published_revision_id
                ),
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(1)
                .select_from(DRAFTS.subquery())
                .where(DRAFTS.subquery().c.page_id == DocRevision.page_id)
            )
        ),
        sa.select(DocRevision).where(
            sa.exists(
                sa.select(DocPage.id)
                .where(DocPage.revision_id == DocRevision.id)
                .union(sa.select(DocPage.id))
            )
        ),
        sa.select(sa.func.octet_length(DocRevision.position)),
        sa.select(sa.func.octet_length(sa.func.to_json(DocRevision.slug))),
        sa.select(DocRevision.id).where(
            sa.func.octet_length(sa.column("code", sa.CHAR(4))) == 4
        ),
        sa.select(sa.cast(sa.func.to_json(DocRevision.position), sa.Text)),
        sa.select(sa.cast(sa.func.to_json(DocPage.updated_at), sa.Text)),
        sa.select(sa.cast(sa.func.to_json(DocPage.id), sa.Text)),
        sa.select(DocRevision.id).where(
            sa.cast(sa.func.to_json(sa.column("payload", postgresql.JSONB())), sa.Text)
            == "{}"
        ),
        sa.select(sa.cast(DocRevision.position, sa.Text)),
        sa.select(sa.cast(DocRevision.slug, sa.VARCHAR(2))),
        sa.select(sa.cast(DocRevision.slug, sa.Integer)),
        sa.select(sa.func.coalesce(DocRevision.slug, sa.func.upper(DocRevision.slug))),
        sa.select(sa.func.coalesce(DocRevision.position, DocRevision.slug)),
        sa.select(sa.func.coalesce(DocPage.updated_at, DocPage.updated_at)),
        sa.select(sa.func.coalesce(DocPage.id, GUIDE)),
        sa.select(sa.func.coalesce(DocComment.public, True)),
        sa.select(sa.literal(1) + sa.literal(2) + DocRevision.slug),
        sa.select(sa.literal(1) + sa.literal(2) + DocPage.updated_at),
        sa.select(
            sa.literal(1)
            + sa.func.octet_length(DocRevision.slug)
            + sa.func.to_json(DocRevision.slug)
        ),
        sa.select(sa.literal(1) + sa.literal(2) + sa.literal(1.5)),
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
        "distinct on without an order",
        "distinct on with another order first",
        "group by",
        "having",
        "unknown function",
        "contains without autoescape",
        "uncorrelated exists",
        "exists correlate none",
        "exists correlate excluding outer",
        "exists correlate_except outer",
        "exists without where",
        "exists without correlated where",
        "exists without inner table",
        "exists with join",
        "exists with count aggregate",
        "exists with max aggregate",
        "exists with literal_column aggregate",
        "exists with distinct",
        "exists with group by",
        "exists with having",
        "exists with limit",
        "exists with offset",
        "exists with fetch",
        "exists with order by",
        "exists with cte",
        "exists with nested exists",
        "exists over subquery",
        "exists over compound union",
        "octet_length on integer",
        "octet_length on uncast to_json",
        "octet_length on CHAR",
        "to_json on integer",
        "to_json on timestamp",
        "to_json on uuid",
        "to_json on jsonb",
        "cast integer to text",
        "cast text to bounded varchar",
        "cast text to integer",
        "coalesce with invalid trailing arg",
        "coalesce mixed int and text",
        "coalesce on datetime",
        "coalesce on uuid",
        "coalesce on bool",
        "add clauselist with text",
        "add clauselist with datetime",
        "add clauselist with to_json",
        "add clauselist with float",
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
