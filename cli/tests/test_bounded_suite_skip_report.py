"""The record each lane writes of the tests it skipped, and the run's recap of it."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from test_bounded_suite import _run, _write

from scripts.lanes import bounded_suite


def _skips(*reasons: str) -> str:
    """A test file whose tests each skip, one for every one of *reasons*."""
    tests = "".join(
        f"\n\ndef test_{n}():\n    pytest.skip({reason!r})\n"
        for n, reason in enumerate(reasons)
    )
    return "import pytest\n" + tests


def test_a_skipped_test_is_named_with_its_file_and_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A skip exits 0 as a pass does, so the run ends by naming each skipped file."""
    reason = "`temporal` is not on PATH"
    files = {
        "test_tool.py": _skips(reason, reason),
        "test_ok.py": "def test_ok():\n    pass\n",
    }
    assert _run(tmp_path, files) == 0
    out = capsys.readouterr().out.rstrip()
    assert out.endswith(
        "bounded-suite: 2 skipped (not run), by file:\n"
        f"bounded-suite: skipped 2 in test_tool.py: {reason}"
    )


def test_a_skip_raised_in_a_helper_is_named_under_the_selected_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pytest's own summary names the helper that called `pytest.skip`; the gate's
    record names the file the push selected."""
    helper = "import pytest\n\n\ndef need(tool):\n    pytest.skip(f'{tool} missing')\n"
    test = "import tools\n\n\ndef test_uses():\n    tools.need('node')\n"
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "tools.py": helper,
            "test_uses.py": test,
        },
    )
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(tmp_path / "test_uses.py")]]
    assert bounded_suite.run(planned, budget, [], cwd=tmp_path) == 0
    assert "bounded-suite: skipped 1 in test_uses.py: node missing" in (
        capsys.readouterr().out
    )


def test_a_module_that_skips_at_import_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file skipped whole, as `importorskip` does, is counted like a skipped test."""
    gone = "import pytest\n\npytest.importorskip('no_such_module_for_the_gate')\n"
    files = {"test_gone.py": gone, "test_ok.py": "def test_ok():\n    pass\n"}
    assert _run(tmp_path, files) == 0
    reason = "could not import 'no_such_module_for_the_gate': No module named "
    reason += "'no_such_module_for_the_gate'"
    assert (
        f"bounded-suite: skipped 1 in test_gone.py: {reason}" in capsys.readouterr().out
    )


def test_every_lane_names_the_skips_it_saw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two lanes each skip one file; the recap lists both, in file order."""
    files = {
        "test_a.py": _skips("node is missing"),
        "test_b.py": _skips("mise is missing"),
    }
    assert _run(tmp_path, files, lanes=2) == 0
    out = capsys.readouterr().out.rstrip()
    assert out.endswith(
        "bounded-suite: 2 skipped (not run), by file:\n"
        "bounded-suite: skipped 1 in test_a.py: node is missing\n"
        "bounded-suite: skipped 1 in test_b.py: mise is missing"
    )


def test_two_tests_in_one_file_skipping_for_different_reasons_get_a_row_each(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file's skips are counted for each reason, so the recap keeps both, in reason
    order, and the total still adds them."""
    files = {"test_tool.py": _skips("node is missing", "mise is missing")}
    assert _run(tmp_path, files) == 0
    out = capsys.readouterr().out.rstrip()
    assert out.endswith(
        "bounded-suite: 2 skipped (not run), by file:\n"
        "bounded-suite: skipped 1 in test_tool.py: mise is missing\n"
        "bounded-suite: skipped 1 in test_tool.py: node is missing"
    )


def test_a_skip_whose_report_is_not_the_usual_tuple_is_still_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hook may leave a skipped report's text as a plain string; naming it must not
    turn the run into an internal error."""
    hook = (
        "import pytest\n\n\n@pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    report = (yield).get_result()\n"
        "    if report.skipped:\n        report.longrepr = 'plain reason'\n"
    )
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "conftest.py": hook,
            "test_tool.py": _skips("ignored"),
        },
    )
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(tmp_path / "test_tool.py")]]
    assert bounded_suite.run(planned, budget, [], cwd=tmp_path) == 0
    assert "bounded-suite: skipped 1 in test_tool.py: plain reason" in (
        capsys.readouterr().out
    )


def test_a_test_printing_a_skip_line_is_not_counted_as_a_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing test's output reaches the log, as a nested run's record does; only the
    skips the lane's own plugin reports count."""
    noisy = (
        "def test_noisy():\n"
        "    print('bounded-suite: skipped 9 in ghost.py: not skipped')\n"
        "    print('bounded-suite: skipped-x')\n"
        "    assert False\n"
    )
    assert _run(tmp_path, {"test_noisy.py": noisy}) == 1
    out = capsys.readouterr().out
    assert "in ghost.py: not skipped" in out
    assert "skipped (not run)" not in out


def test_a_run_with_nothing_skipped_prints_no_skip_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An expected failure is not a skip, and a clean run adds nothing to its record."""
    xfail = "import pytest\n\n\n@pytest.mark.xfail\ndef test_x():\n    assert False\n"
    files = {"test_x.py": xfail, "test_ok.py": "def test_ok():\n    pass\n"}
    assert _run(tmp_path, files) == 0
    assert "skipped" not in capsys.readouterr().out


@pytest.mark.parametrize("silenced", ["argument", "environment"])
def test_a_run_that_silences_pytests_summary_still_names_its_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], silenced: str
) -> None:
    """`--no-summary` stops pytest's terminal summary hook, so the record comes from
    the reporting hooks, which no option stops."""
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_tool.py": _skips("node missing"),
        },
    )
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(tmp_path / "test_tool.py")]]
    args = ["--no-summary"] if silenced == "argument" else []
    environment = (
        dict(os.environ, PYTEST_ADDOPTS="--no-summary")
        if silenced == "environment"
        else None
    )
    code = bounded_suite.run(
        planned, budget, args, cwd=tmp_path, environment=environment
    )
    assert code == 0
    assert "bounded-suite: skipped 1 in test_tool.py: node missing" in (
        capsys.readouterr().out
    )


def test_a_chunk_that_skips_then_goes_over_its_share_still_names_the_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An over-budget exit ends pytest before its summary; the skip the lane had
    already counted stays in the run's record."""
    monkeypatch.setenv(bounded_suite.SHARE, "1")
    monkeypatch.setattr(bounded_suite, "INTERVAL", 3600.0)
    files = {"test_a.py": _skips("node missing") + "\n\ndef test_after():\n    pass\n"}
    assert _run(tmp_path, files) == bounded_suite.OVER_BUDGET
    assert "bounded-suite: skipped 1 in test_a.py: node missing" in (
        capsys.readouterr().out
    )


def test_a_chunk_run_again_a_file_at_a_time_names_each_skip_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The over-budget attempt's skips are not counted as well as those of the files'
    own runs that replace it."""
    monkeypatch.setenv(bounded_suite.SHARE, "1")
    monkeypatch.setattr(bounded_suite, "INTERVAL", 3600.0)
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_a.py": _skips("node missing"),
            "test_b.py": "def test_b():\n    pass\n",
        },
    )
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(tmp_path / "test_a.py"), str(tmp_path / "test_b.py")]]
    code = bounded_suite.run(planned, budget, [], cwd=tmp_path)
    assert code == bounded_suite.OVER_BUDGET
    assert "bounded-suite: 1 skipped (not run), by file:" in capsys.readouterr().out


def test_a_lane_killed_after_a_skip_still_names_the_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The memory guard kills a lane with SIGKILL, so what it had reported to the
    record by then is all the run can name."""
    killed = _skips("node missing") + (
        "\n\ndef test_killed():\n    import os, signal\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    assert _run(tmp_path, {"test_a.py": killed}) == 128 + 9
    assert "bounded-suite: skipped 1 in test_a.py: node missing" in (
        capsys.readouterr().out
    )


def test_a_failing_test_beside_a_skip_still_names_the_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run that fails exits 1 as it did, and its recap still lists the skip."""
    both = _skips("node missing") + "\n\ndef test_fails():\n    assert False\n"
    assert _run(tmp_path, {"test_a.py": both}) == 1
    out = capsys.readouterr().out
    assert "bounded-suite: skipped 1 in test_a.py: node missing" in out
    assert "bounded-suite: 1 skipped (not run), by file:" in out


def test_a_record_cut_short_by_a_kill_keeps_its_complete_rows(tmp_path: Path) -> None:
    """A kill mid-append cuts the last line short; the complete rows before it count."""
    record = tmp_path / "chunk1.skips"
    whole = '["test_a.py", "node missing"]\n'
    record.write_text(whole * 2 + '["test_b.py", "mise mis')
    assert bounded_suite.skip_rows(record) == [("test_a.py", "node missing", 2)]


def test_a_line_that_is_not_json_before_the_last_is_an_error(tmp_path: Path) -> None:
    """Only a kill cuts a line, and only the last, so a bad line before it is a bug."""
    record = tmp_path / "chunk1.skips"
    record.write_text('["test_a.py", "node missing"]\nnot json\n["test_b.py", "x"]\n')
    with pytest.raises(json.JSONDecodeError):
        bounded_suite.skip_rows(record)


def test_a_chunk_run_again_keeps_the_skips_of_files_it_never_reran(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file-by-file re-run stops at its first fatal exit, so a file it never reached
    keeps the skip its chunk's first run reported."""
    monkeypatch.setenv(bounded_suite.SHARE, "1")
    monkeypatch.setattr(bounded_suite, "INTERVAL", 3600.0)
    gone = "import pytest\n\npytest.importorskip('no_such_module_for_the_gate')\n"
    _write(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_a.py": "def test_a():\n    pass\n",
            "test_b.py": gone,
        },
    )
    budget = bounded_suite.Budget("t", 1, 512, 1)
    planned = [[str(tmp_path / "test_a.py"), str(tmp_path / "test_b.py")]]
    assert (
        bounded_suite.run(planned, budget, [], cwd=tmp_path)
        == bounded_suite.OVER_BUDGET
    )
    out = capsys.readouterr().out
    assert "bounded-suite: skipped 1 in test_b.py: " in out
    assert "bounded-suite: 1 skipped (not run), by file:" in out
