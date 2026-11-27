"""Independent, evidence-based task taxonomy extraction and resolution."""

from __future__ import annotations

import asyncio

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import TaskTaxonomySuggestion, TaskTaxonomyTerm
from ge_api.services.task_taxonomy import (
    ExtractedTaxonomy,
    ResolvedTaxonomy,
    TaxonomyCandidate,
    TaxonomySuggestionDecision,
    extract_taxonomy,
    normalize_taxonomy_key,
    resolve_taxonomies,
    resolve_taxonomy,
    set_taxonomy_alias,
)


def test_domain_and_category_are_not_synonyms() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"domain": "Sports", "category": "Research"}},
        dataset=None,
        readmes={},
        dataset_id="gair/agencybench",
    )

    assert extracted.domain == TaxonomyCandidate("Sports", "task.metadata.domain")
    assert extracted.category == TaxonomyCandidate("Research", "task.metadata.category")


def test_explicit_sector_and_occupation_map_to_domain_and_category() -> None:
    extracted = extract_taxonomy(
        task={
            "metadata": {
                "sector": "Professional, Scientific, and Technical Services",
                "occupation": "Accountants and Auditors",
            }
        },
        dataset=None,
        readmes={},
        dataset_id="gdpval/gdpval",
    )

    assert extracted.domain == TaxonomyCandidate(
        "Professional, Scientific, and Technical Services",
        "task.metadata.sector:domain",
    )
    assert extracted.category == TaxonomyCandidate(
        "Accountants and Auditors",
        "task.metadata.occupation:category",
    )


def test_cosmetic_variants_share_one_key() -> None:
    assert normalize_taxonomy_key(" Private-Equity ") == "private equity"
    assert normalize_taxonomy_key("private_equity") == "private equity"


def test_agencybench_legacy_upstream_domain_means_category() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"upstream_domain": "Research"}},
        dataset=None,
        readmes={},
        dataset_id="gair/agencybench",
    )

    assert extracted.domain is None
    assert extracted.category == TaxonomyCandidate(
        "Research", "task.metadata.upstream_domain:agencybench-category"
    )


def test_frontierscience_subject_is_domain_evidence() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"subject": "physics"}},
        dataset=None,
        readmes={},
        dataset_id="openai/frontierscience",
    )

    assert extracted.domain == TaxonomyCandidate(
        "physics", "task.metadata.subject:frontierscience-domain"
    )


def test_deepsearchqa_problem_category_is_domain_evidence() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"problem_category": "Politics & Government"}},
        dataset=None,
        readmes={},
        dataset_id="google/deepsearchqa",
    )

    assert extracted.domain == TaxonomyCandidate(
        "Politics & Government",
        "task.metadata.problem_category:deepsearchqa-domain",
    )


def test_visualtoolbench_prompt_category_is_domain_evidence() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"prompt_category": "sports"}},
        dataset=None,
        readmes={},
        dataset_id="scaleai/visualtoolbench",
    )

    assert extracted.domain == TaxonomyCandidate(
        "sports", "task.metadata.prompt_category:visualtoolbench-domain"
    )


def test_benchmark_specific_domain_fields_do_not_leak_to_other_datasets() -> None:
    extracted = extract_taxonomy(
        task={
            "metadata": {
                "subject": "physics",
                "problem_category": "Politics & Government",
                "prompt_category": "sports",
            }
        },
        dataset=None,
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain is None


def test_empty_metadata_key_is_not_domain_evidence() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"": "not a domain"}},
        dataset=None,
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain is None


def test_unmarked_prose_and_generic_tags_do_not_guess() -> None:
    extracted = extract_taxonomy(
        task={"task": {"keywords": ["sports", "research"]}},
        dataset=None,
        readmes={"README.md": "An NBA research task."},
        dataset_id="gair/agencybench",
    )

    assert extracted == ExtractedTaxonomy(domain=None, category=None)


def test_task_metadata_precedes_dataset_taxonomy() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"domain": "Healthcare", "category": "Investigation"}},
        dataset={"domain": "Medicine", "category": "Research"},
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain == TaxonomyCandidate("Healthcare", "task.metadata.domain")
    assert extracted.category == TaxonomyCandidate(
        "Investigation", "task.metadata.category"
    )


def test_invalid_first_dataset_alias_does_not_hide_valid_alias() -> None:
    extracted = extract_taxonomy(
        task={},
        dataset={"domain": "x" * 101, "dataset": {"domain": "Sports"}},
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain == TaxonomyCandidate("Sports", "dataset.domain")


def test_marked_tags_are_evidence_for_their_own_namespace() -> None:
    extracted = extract_taxonomy(
        task={
            "metadata": {"tags": ["domain:Sports", "category/research"]},
            "task": {"keywords": ["domain/Media"]},
        },
        dataset=None,
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain == TaxonomyCandidate("Sports", "task.tags.domain")
    assert extracted.category == TaxonomyCandidate("research", "task.tags.category")


def test_invalid_first_marked_tag_does_not_hide_valid_tag() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"tags": [f"domain:{'x' * 101}", "domain:Sports"]}},
        dataset=None,
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain == TaxonomyCandidate("Sports", "task.tags.domain")


def test_readme_headings_and_tables_are_explicit_evidence() -> None:
    heading = extract_taxonomy(
        task={},
        dataset=None,
        readmes={"README.md": "# Domain: Sports\n## Category: Research\n"},
        dataset_id=None,
    )
    table = extract_taxonomy(
        task={},
        dataset=None,
        readmes={
            "README.md": "| Field | Value |\n| --- | --- |\n| Domain | Medicine |\n"
            "| Category | Diagnosis |\n"
        },
        dataset_id=None,
    )

    assert heading.domain == TaxonomyCandidate(
        "Sports", "readme.heading.domain:README.md"
    )
    assert heading.category == TaxonomyCandidate(
        "Research", "readme.heading.category:README.md"
    )
    assert table.domain == TaxonomyCandidate(
        "Medicine", "readme.table.domain:README.md"
    )
    assert table.category == TaxonomyCandidate(
        "Diagnosis", "readme.table.category:README.md"
    )


def test_invalid_first_readme_label_does_not_hide_valid_label() -> None:
    extracted = extract_taxonomy(
        task={},
        dataset=None,
        readmes={"README.md": f"# Domain: {'x' * 101}\n# Domain: Sports\n"},
        dataset_id="example/benchmark",
    )

    assert extracted.domain == TaxonomyCandidate(
        "Sports", "readme.heading.domain:README.md"
    )


def test_converter_description_prefix_is_domain_evidence() -> None:
    extracted = extract_taxonomy(
        task={"task": {"description": "Bioinformatics / hb002: find organism"}},
        dataset=None,
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain == TaxonomyCandidate(
        "Bioinformatics", "task.task.description:domain-prefix"
    )
    assert extracted.category is None


def test_incidental_slash_in_prompt_is_not_domain_evidence() -> None:
    extracted = extract_taxonomy(
        task={
            "task": {
                "description": (
                    "Act as the analyst on a management-consulting team across two "
                    "client matters and compare three scenarios (Retain / Transition / "
                    "Exit) before completing Matter B: produce the final "
                    "recommendation."
                )
            }
        },
        dataset=None,
        readmes={},
        dataset_id="lhtb/lhtb",
    )

    assert extracted.domain is None
    assert extracted.category is None


def test_description_prefix_requires_nearby_subject_separator() -> None:
    extracted = extract_taxonomy(
        task={"task": {"description": f"Finance / {'x' * 65}: complete the analysis"}},
        dataset=None,
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain is None


def test_oversized_explicit_taxonomy_label_is_ignored() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"domain": "x" * 101}},
        dataset=None,
        readmes={},
        dataset_id="example/benchmark",
    )

    assert extracted.domain is None


async def test_confirmed_alias_resolves_to_the_canonical_label(session, users) -> None:
    session.add(
        TaskTaxonomyTerm(
            kind="category",
            normalized_key="investigation",
            canonical_label="Investigation",
        )
    )
    await session.flush()
    await set_taxonomy_alias(
        session,
        kind="category",
        alias="Research",
        canonical_label="Investigation",
        created_by=users["admin"],
    )

    resolved = await resolve_taxonomy(
        session,
        ExtractedTaxonomy(
            domain=None,
            category=TaxonomyCandidate("research", "task.metadata.category"),
        ),
        catalog_dataset_id=None,
        source_task_id=None,
        persist=True,
    )

    assert resolved.category == "Investigation"


async def test_first_seen_canonical_display_is_stable(session) -> None:
    first = await resolve_taxonomy(
        session,
        ExtractedTaxonomy(
            domain=TaxonomyCandidate("Private Equity", "task.metadata.domain"),
            category=None,
        ),
        catalog_dataset_id=None,
        source_task_id=None,
        persist=True,
    )
    second = await resolve_taxonomy(
        session,
        ExtractedTaxonomy(
            domain=TaxonomyCandidate("private-equity", "task.metadata.domain"),
            category=None,
        ),
        catalog_dataset_id=None,
        source_task_id=None,
        persist=True,
    )

    assert first.domain == "Private Equity"
    assert second.domain == "Private Equity"
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(TaskTaxonomyTerm))
        == 1
    )


async def test_near_match_stays_separate_and_creates_a_suggestion(session) -> None:
    session.add(
        TaskTaxonomyTerm(
            kind="category",
            normalized_key="customer support",
            canonical_label="Customer Support",
        )
    )
    await session.flush()

    resolved = await resolve_taxonomy(
        session,
        ExtractedTaxonomy(
            domain=None,
            category=TaxonomyCandidate("Customer Supports", "task.metadata.category"),
        ),
        catalog_dataset_id="example/benchmark",
        source_task_id="task-1",
        persist=True,
    )

    assert resolved.category == "Customer Supports"
    assert len(resolved.suggestions) == 1
    assert resolved.suggestions[0].proposed_label == "Customer Support"
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(TaskTaxonomySuggestion)
        )
        == 1
    )


async def test_re_resolving_an_existing_near_match_suggestion_is_idempotent(
    session,
) -> None:
    session.add(
        TaskTaxonomyTerm(
            kind="category",
            normalized_key="customer support",
            canonical_label="Customer Support",
        )
    )
    await session.flush()
    extracted = ExtractedTaxonomy(
        domain=None,
        category=TaxonomyCandidate("Customer Supports", "task.metadata.category"),
    )

    await resolve_taxonomy(
        session,
        extracted,
        catalog_dataset_id="example/benchmark",
        source_task_id="task-1",
        persist=True,
    )
    candidate_term = await session.get(
        TaskTaxonomyTerm,
        ("category", "customer supports"),
    )
    assert candidate_term is not None
    await session.delete(candidate_term)
    await session.flush()

    resolved_again = await resolve_taxonomy(
        session,
        extracted,
        catalog_dataset_id="example/benchmark",
        source_task_id="task-1",
        persist=True,
    )

    assert resolved_again.category == "Customer Supports"
    assert len(resolved_again.suggestions) == 1
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(TaskTaxonomySuggestion)
        )
        == 1
    )


def _requests() -> list[tuple[ExtractedTaxonomy, str | None, str | None]]:
    """Exact, aliased, near-miss and new labels; one new label is asked twice, spelled
    two ways."""
    pairs = [
        ("finance", "research"),
        ("financee", None),
        ("Data Ops", "Investigation"),
        ("data-ops", None),
    ]
    return [
        (
            ExtractedTaxonomy(
                domain=TaxonomyCandidate(domain, "task.metadata.domain"),
                category=(
                    TaxonomyCandidate(category, "task.metadata.category")
                    if category
                    else None
                ),
            ),
            "dataset/one",
            f"task-{index}",
        )
        for index, (domain, category) in enumerate(pairs)
    ]


async def test_a_batch_resolves_and_stores_each_request_in_order(
    session, users
) -> None:
    """Exact, aliased, near-miss and new labels resolve in request order (a term made
    for one request serves the next), and the batch stores its terms and suggestion."""
    session.add_all(
        [
            TaskTaxonomyTerm(
                kind="domain", normalized_key="finance", canonical_label="Finance"
            ),
            TaskTaxonomyTerm(
                kind="category",
                normalized_key="investigation",
                canonical_label="Investigation",
            ),
        ]
    )
    await session.flush()
    await set_taxonomy_alias(
        session,
        kind="category",
        alias="Research",
        canonical_label="Investigation",
        created_by=users["admin"],
    )

    resolved = await resolve_taxonomies(session, _requests(), persist=True)

    near = TaxonomySuggestionDecision(
        kind="domain",
        raw_value="financee",
        normalized_value="financee",
        proposed_key="finance",
        proposed_label="Finance",
        reason="sequence_similarity:0.93",
        source="task.metadata.domain",
    )
    assert resolved == [
        ResolvedTaxonomy("Finance", "Investigation", ()),
        ResolvedTaxonomy("financee", None, (near,)),  # A new term keeps its spelling.
        ResolvedTaxonomy("Data Ops", "Investigation", ()),
        ResolvedTaxonomy("Data Ops", None, ()),
    ]
    terms = await session.execute(
        sa.select(
            TaskTaxonomyTerm.kind,
            TaskTaxonomyTerm.normalized_key,
            TaskTaxonomyTerm.canonical_label,
        ).order_by(TaskTaxonomyTerm.kind, TaskTaxonomyTerm.normalized_key)
    )
    assert [tuple(row) for row in terms] == [
        ("category", "investigation", "Investigation"),
        ("domain", "data ops", "Data Ops"),
        ("domain", "finance", "Finance"),
        ("domain", "financee", "financee"),
    ]
    suggestions = await session.execute(
        sa.select(
            TaskTaxonomySuggestion.kind,
            TaskTaxonomySuggestion.catalog_dataset_id,
            TaskTaxonomySuggestion.source_task_id,
            TaskTaxonomySuggestion.raw_value,
            TaskTaxonomySuggestion.normalized_value,
            TaskTaxonomySuggestion.proposed_key,
            TaskTaxonomySuggestion.reason,
        )
    )
    assert [tuple(row) for row in suggestions] == [
        (
            "domain",
            "dataset/one",
            "task-1",
            "financee",
            "financee",
            "finance",
            "sequence_similarity:0.93",
        )
    ]


async def test_a_batch_writes_more_suggestions_than_one_statement_can_bind(
    session,
) -> None:
    """100 new labels, each near every earlier one, make 4,950 suggestions: 34,650
    values, past the 32,767 binds asyncpg allows one statement."""
    requests = [
        (
            ExtractedTaxonomy(
                domain=TaxonomyCandidate(
                    f"customer-support-specialist-{index:03d}", "task.metadata.domain"
                ),
                category=None,
            ),
            "dataset/one",
            f"task-{index}",
        )
        for index in range(100)
    ]

    await resolve_taxonomies(session, requests, persist=True)

    # Any two of these labels are at least 0.93 similar, so every pair counts: 4,950.
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(TaskTaxonomySuggestion)
        )
        == 4950
    )


async def test_a_batch_takes_a_term_committed_after_its_read_as_found(
    isolated_engine,
) -> None:
    """When another publish commits a term after the batch reads the terms, the batch
    takes it as found with that publish's label, as a fresh read would have."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as other, factory() as batch:
        other.add(
            TaskTaxonomyTerm(
                kind="domain", normalized_key="data ops", canonical_label="DATA OPS"
            )
        )
        await other.flush()
        inserting = asyncio.Event()

        def note(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
            """Mark the batch's term insert, sent after its read."""
            if statement.startswith("INSERT INTO task_taxonomy_terms"):
                inserting.set()

        connection = (await batch.connection()).sync_connection
        assert connection is not None
        sa.event.listen(connection, "before_cursor_execute", note)
        request = ExtractedTaxonomy(
            domain=TaxonomyCandidate("Data Ops", "task.metadata.domain"), category=None
        )
        pending = asyncio.create_task(
            resolve_taxonomies(batch, [(request, None, None)], persist=True)
        )
        inserted = asyncio.create_task(inserting.wait())
        await asyncio.wait({pending, inserted}, return_when=asyncio.FIRST_COMPLETED)
        if not inserted.done():
            inserted.cancel()
            raise AssertionError(f"no term insert was sent: {pending.result()!r}")
        await other.commit()
        [resolved] = await pending
        await batch.rollback()

    assert resolved.domain == "DATA OPS"
    assert resolved.suggestions == ()
