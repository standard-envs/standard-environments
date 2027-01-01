"""Keep standalone service tables out of refinement job grants in both scripts."""

import re
from pathlib import Path

import pytest

REFINEMENT = Path(__file__).resolve().parents[3] / "infra" / "refinement"


@pytest.mark.parametrize(
    ("script", "scope"),
    [
        ("check_roles.sql", "AND NOT (c.relnamespace = to_regnamespace(person) AND "),
        (
            "grant_refinement.sql",
            "WHERE c.relnamespace = to_regnamespace(owner) "
            "AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT (",
        ),
    ],
)
def test_job_grants_exclude_standalone_service_tables(script: str, scope: str) -> None:
    """Require the name exception to stay inside the standalone-table predicate."""
    sql = " ".join((REFINEMENT / script).read_text().split())
    standalone = (
        " AND c.relkind = 'r' AND NOT c.relispartition"
        " AND NOT EXISTS (SELECT FROM pg_catalog.pg_inherits"
        " WHERE inhrelid = c.oid OR inhparent = c.oid))"
    )
    exclusion = re.search(
        re.escape(scope) + r"c\.relname IN \(([^)]+)\)" + re.escape(standalone), sql
    )

    assert exclusion is not None
    names = {name.strip() for name in exclusion[1].split(",")}
    assert names == {
        "'owner_artifact_intents'",
        "'owner_request_evidence'",
        "'owner_setting_evidence'",
    }
