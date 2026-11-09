"""A contributor's database grant stays additive, unlike the runtime's."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "infra/control-plane/scripts/grant_developer.sql"
INSTRUCTIONS = (
    "CONTRIBUTING.md",
    "infra/control-plane/dev/developers.tf",
    "okf/architectures/gcp-control-plane.md",
    "okf/runbooks/cloud-sql-database-cutover.md",
    "okf/runbooks/nightly-database-dumps.md",
)


def test_developer_grant_never_revokes() -> None:
    """Revoking from PUBLIC here would reach every other database login."""
    statements = [
        line for line in SCRIPT.read_text().splitlines() if not line.startswith("--")
    ]
    assert "GRANT" in "\n".join(statements)
    assert "REVOKE" not in "\n".join(statements).upper()


def test_contributor_instructions_name_the_additive_grant() -> None:
    """Every place that tells an operator to grant a contributor names this script."""
    for path in INSTRUCTIONS:
        assert "grant_developer.sql" in (ROOT / path).read_text(), path
