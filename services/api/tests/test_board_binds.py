"""The board's stored-cells and cells SQL read exactly the binds their callers pass."""

import re

from ge_api.services import analyze_cells, analyze_stats
from ge_api.services import analyze_queries as q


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
