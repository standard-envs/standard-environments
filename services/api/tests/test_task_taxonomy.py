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






