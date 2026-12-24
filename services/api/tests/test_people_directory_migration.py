"""The migration that orders the stored People list keeps its triggers and times."""

from pathlib import Path


def test_a_user_row_update_does_not_write_has_identity() -> None:
    """The identity trigger owns `has_identity` after the directory row exists."""
    path = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / "20261202_people_snapshot_order.py"
    )
    text = path.read_text()
    update = text.split("ON CONFLICT", 1)[1].split("RETURN NEW", 1)[0]
    assert "has_identity" not in update
    assert "EXISTS" in text.split("ON CONFLICT", 1)[0]
    upgrade = text.split("def upgrade", 1)[1].split("def downgrade", 1)[0]
    assert "UPDATE people_directory_rows" in upgrade
    assert "EXISTS (SELECT 1 FROM identities" in upgrade
    lock = "LOCK TABLE people_directory_rows IN SHARE ROW EXCLUSIVE MODE"
    assert lock in upgrade
    assert upgrade.index(lock) < upgrade.index("UPDATE people_directory_rows")


def test_a_seeded_directory_keeps_its_cursor_check_time() -> None:
    """A configured install keeps the deletion warning from its cursor."""
    path = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / "20261202_people_snapshot_order.py"
    )
    upgrade = path.read_text().split("def upgrade", 1)[1].split("def downgrade", 1)[0]
    assert "SET configured = false" not in upgrade
    assert "SET checked_at = cursor.checked_at" in upgrade
    assert "HAVING count(*) = 1" in upgrade
    assert "ORDER BY checked_at DESC" not in upgrade
    assert "state.checked_at IS NULL" in upgrade
    assert "cursor.checked_at IS NOT NULL" in upgrade
    assert upgrade.index("SET checked_at = cursor.checked_at") < upgrade.index(
        "LOCK TABLE"
    )


def test_a_downgrade_does_not_mark_an_unchecked_directory_configured() -> None:
    """A page read can store an unconfigured directory with no check time.

    Downgrade must not turn that row into a never-run deletion warning.
    """
    path = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / "20261202_people_snapshot_order.py"
    )
    downgrade = path.read_text().split("def downgrade", 1)[1]
    assert "SET configured = true" not in downgrade
