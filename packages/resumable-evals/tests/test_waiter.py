import sys
import time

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


def test_a_directory_gone_before_its_watch_is_added_is_looked_for_again(
    tmp_path, monkeypatch
):
    """If the directory vanishes between the check and inotify_add_watch (ENOENT),
    the waiter looks for the nearest directory again rather than exiting."""
    import errno
    import os

    from resumable_evals import waiter

    (tmp_path / "f").write_text("ready")
    inotify, _ = os.pipe()
    adds = []

    class Libc:
        """inotify whose first watch finds its directory gone."""

        def inotify_init1(self, flags):
            """A readable fd standing in for the inotify one."""
            return inotify

        def inotify_add_watch(self, fd, path, mask):
            """Fail with ENOENT the first time, then succeed."""
            adds.append(path)
            return -1 if len(adds) == 1 else 1

    monkeypatch.setattr(waiter.ctypes, "CDLL", lambda *a, **k: Libc())
    monkeypatch.setattr(waiter.ctypes, "get_errno", lambda: errno.ENOENT)
    assert waiter.wait_file(time.monotonic() + 1, str(tmp_path / "f"), "ready")
    assert adds[0] == adds[1]  # the nearest directory, looked for and watched again
