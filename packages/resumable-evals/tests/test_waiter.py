import sys

import pytest

from resumable_evals import waiter


def test_the_waiter_imports_on_python_3_8():
    """Its annotations stay strings, so 3.8 never evaluates ``list[...]``."""
    assert waiter.wait_pids.__annotations__["groups"] == "list[tuple[int, list[int]]]"


@pytest.mark.skipif(sys.platform == "linux", reason="checks the refusal off Linux")
def test_waiting_for_processes_off_linux_says_what_it_needs():
    """Off Linux the pids mode exits with what it needs, not a traceback."""
    with pytest.raises(SystemExit, match="Linux pidfds and Python 3.9"):
        waiter.main(["pids", "1", "1:1"])
