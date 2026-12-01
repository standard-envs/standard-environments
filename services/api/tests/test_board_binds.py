"""The board's stored-cells and cells SQL: the binds their callers pass, and the stored
keys they read."""

import re

from ge_api.services import analyze_cells, analyze_stats
from ge_api.services import analyze_queries as q
from ge_api.services.metric_registry import REWARD_PREFIX, STORED_METRICS


def _binds(sql: str) -> set[str]:
    """The `:name` bind parameters a statement reads, Postgres `::` casts excluded."""
    return set(re.findall(r"(?<![:\w]):([A-Za-z_]\w*)", sql))


def test_stored_cells_read_every_bind_they_are_passed_and_no_other():
    """A bind `stored_params` passes that `STORED` never reads is dead, as `graders`
    was."""
    assert _binds(analyze_cells.STORED) == set(analyze_cells.stored_params([]))


def test_every_bind_the_cells_query_reads_is_one_the_board_passes():
    """A bind `CELLS` reads but `_binds` drops fails the board's store at run time."""
    passed = analyze_stats._binds({"configs": [], "trials": [], "meta": []})
    assert _binds(q.CELLS) <= set(passed)


# Review finding (seed a legacy row and read the board) does not hold: tests build no
# database rows (principal, 2026-12-01). Run read-only on production that day, this
# predicate admitted none of the 31,186 stored rows under the 113 dropped keys.
def test_the_trial_rows_read_only_the_registrys_keys_and_reward_dimensions():
    """A stored key the registry no longer names, such as a `criteria_pass:` row stored
    before STA-110, reaches no cell while its rows wait for the migration."""
    for sql in (q.BASE, q.KEYED_BASE, analyze_cells.STORED):
        named = re.search(r"x\.metric_key IN \(([^)]*)\)", sql)
        assert named, "RAW reads every stored key"
        assert set(re.findall(r"'([^']+)'", named.group(1))) == {
            m.key for m in STORED_METRICS
        }
        assert f"starts_with(x.metric_key, '{REWARD_PREFIX}')" in sql


def test_no_cell_query_reads_the_criterion_results():
    """No `judge:` cell is built: the cell SQL reads no `trial_criterion_results` row,
    as BASE's judge branch did before STA-110."""
    for sql in (q.BASE, q.KEYED_BASE, q.CELLS, analyze_cells.STORED):
        assert "trial_criterion_results" not in sql
