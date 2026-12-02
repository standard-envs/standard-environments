"""The revision that drops the account profile trigger brings it back on downgrade."""

from pathlib import Path
from unittest.mock import patch

from run_group_summary_support import _migration

VERSIONS = Path(__file__).resolve().parents[1] / "migrations/versions"
#: The revision that created the trigger and its two functions.
CREATED = _migration(VERSIONS / "20261201_account_profile_rows.py")
DROPPED = _migration(VERSIONS / "20261201_drop_account_profile_trigger.py")


# Review finding (no upgrade test) shown invalid: `test_migration_round_trips` fails
# when upgrade() omits any one drop or all three (the downgrade's CREATE finds the
# object still there) and when it reorders them (the trigger still needs the sync
# function); the mocked-execute test would only echo the three statements.
def test_downgrade_restores_what_the_creating_revision_made() -> None:
    """Downgrade runs that revision's two functions and trigger, in its order."""
    with patch.object(DROPPED.op, "execute") as execute:
        DROPPED.downgrade()

    assert [call.args[0] for call in execute.call_args_list] == [
        CREATED._COMPLETE,
        CREATED._SYNC,
        CREATED._TRIGGER,
    ]
