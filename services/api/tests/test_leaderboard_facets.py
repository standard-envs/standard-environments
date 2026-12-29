"""The shared facet contract, asserted against the golden fixture the TS suite reads."""

import json
from pathlib import Path

import pytest

from ge_api.services.leaderboard_facets import (
    build_team_label,
    extract_workflow_facets,
    filter_competitors,
    group_competitors,
)

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "team_leaderboard_facets.json").read_text()
)
ROWS = FIXTURE["rows"]


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_filter_matches_fixture(case: dict) -> None:
    """Each golden filter keeps exactly the ids it names, in rank order."""
    kept = filter_competitors(FIXTURE[case.get("source", "rows")], case["filters"])
    assert [row["id"] for row in kept] == case["ids"]


@pytest.mark.parametrize("case", FIXTURE["groups"], ids=lambda case: case["name"])
def test_group_matches_fixture(case: dict) -> None:
    """Buckets hold each lineup once, ordered by the lineup's original rank."""
    rows = case.get("rows", FIXTURE[case.get("source", "rows")])
    groups = group_competitors(rows, case["group_by"], step=case.get("step"))
    assert [g["lineups"] for g in groups] == [len(ids) for _, ids in case["buckets"]]
    got = [[group["key"], [row["id"] for row in group["rows"]]] for group in groups]
    assert got == case["buckets"]


def test_facets_match_fixture() -> None:
    """The extractor lists every value the rows carry, sorted, with kind counts."""
    assert extract_workflow_facets(ROWS) == FIXTURE["facets"]
    labels = extract_workflow_facets(FIXTURE["unicode"])["labels"]
    assert list(labels) == ["rank", "Ａ", "😀"]
    assert labels["rank"] == ["Ａ", "😀"]


def test_same_seat_conjunction_rejects_cross_seat_partial_match() -> None:
    """M1 on one seat and high effort on another is not one seat's conjunction."""
    filters = {"seat_filters": [{"model": ["M1"], "reasoning": ["low"]}]}
    assert filter_competitors(ROWS, filters) == []


def test_multi_seat_and_predicate_and_custom_label_rung() -> None:
    """Two predicates match two seats and the kept row holds its Team Rank."""
    filters = {
        "seat_filters": [
            {"role": ["orchestrator"], "model": ["Opus"]},
            {"labels": {"rung": ["HIGH"]}, "model": ["Astra"]},
        ]
    }
    kept = filter_competitors(ROWS, filters)
    assert [(row["id"], row["rank"]) for row in kept] == [("team-a", 2)]


def test_colliding_lineup_labels_gain_a_seat_diff() -> None:
    """Two lineups with one short label are told apart by the seat that differs."""
    lead = {"name": "lead", "role": "orchestrator", "model": "Opus", "cli": "claude"}
    codex = {"name": "dev", "role": "builder", "model": "M1", "cli": "codex"}
    cursor = {"name": "dev", "role": "builder", "model": "M1", "cli": "cursor"}
    first, second = [lead, codex], [lead, cursor]
    assert build_team_label(first, [first, second]).endswith("[dev codex M1/builder]")
    assert build_team_label(second, [first, second]).endswith("[dev cursor M1/builder]")


def test_group_by_label_rung_and_role_deduplicates_lineups() -> None:
    """Two HIGH seats put the lineup in the HIGH bucket once."""
    groups = {group["key"]: group for group in group_competitors(ROWS, "label:rung")}
    assert [row["id"] for row in groups["HIGH"]["rows"]] == [
        "team-a",
        "team-b",
        "team-a2",
    ]
    assert groups["HIGH"]["lineups"] == 3
