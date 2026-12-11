"""The shared credential checks' findings and allow globs: caps, summaries, and a
matcher whose work is budgeted."""

from __future__ import annotations

import io

import pytest
from secret_scan_support import PLATFORM, tar_of

from ge_cli_core import secret_scan
from ge_cli_core.secret_scan import (
    scan_archive_file,
)


def test_the_compiled_allow_matcher_agrees_with_fnmatch() -> None:
    """One compiled pattern answers as each glob would through fnmatchcase."""
    import fnmatch

    patterns = ["environment/repo.tar.gz!*", "tests/*.env", "a?c[0-9]"]
    paths = ["environment/repo.tar.gz!x/y", "tests/a.env", "tests/A.ENV", "abc1", "abc"]
    allowed = secret_scan.allow_matcher(patterns)

    for path in paths:
        expected = any(fnmatch.fnmatchcase(path, p) for p in patterns)
        assert allowed(path) is expected


def test_findings_past_the_caps_are_counted_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paths can repeat a long ancestry per finding, so past the count or byte cap the
    rest are only counted."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDINGS", 3)
    data = tar_of({f"d{index}/.env": b"" for index in range(5)})
    out = secret_scan.Findings()

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert out == [f"a.tar!d{index}/.env: credential file name" for index in range(3)]
    assert out.omitted == 2

    monkeypatch.setattr(secret_scan, "_MAX_FINDING_BYTES", 40)
    capped = secret_scan.Findings()
    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, capped)
    assert (capped, capped.omitted) == (["a.tar!d0/.env: credential file name"], 4)


def test_allowed_findings_never_count_toward_the_refused_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings an allow glob names are listed apart under their own cap, so many
    allowed findings leave nothing refused."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDINGS", 3)
    data = tar_of({f"d{index}/.env": b"" for index in range(5)} | {"x/.netrc": b""})
    out = secret_scan.Findings(["a.tar!d*"])

    scan_archive_file(io.BytesIO(data), "a.tar", len(data), 0, PLATFORM, out)

    assert list(out) == ["a.tar!x/.netrc: credential file name"]
    assert (len(out.allowed), out.allowed.omitted) == (3, 2)


def test_a_path_never_reads_as_the_count_of_omitted_findings() -> None:
    """Findings past the caps are counted in a field, so no path can read as it."""
    out = secret_scan.Findings()

    secret_scan.add_finding(
        out, "more findings not listed: 5.env", "credential file name"
    )
    secret_scan.add_finding(out, "b.env", "credential file name")

    assert out == [
        "more findings not listed: 5.env: credential file name",
        "b.env: credential file name",
    ]
    assert out.omitted == 0


def test_a_glob_for_everything_in_an_archive_allows_the_archive_itself() -> None:
    """`X!*` names what X holds; a finding about X itself, such as the server's
    nested-archive notice, is allowed by it too."""
    out = secret_scan.Findings(["environment/repo.tar.gz!*"])

    secret_scan.add_finding(
        out, "environment/repo.tar.gz", "nested archive not scanned"
    )
    secret_scan.add_finding(out, "environment/repo.tar.gz.bak", "credential file name")

    assert out.allowed == ["environment/repo.tar.gz: nested archive not scanned"]
    assert out == ["environment/repo.tar.gz.bak: credential file name"]


def test_a_summary_counts_findings_past_a_long_first_one() -> None:
    """One finding can fill the byte cap; the summary still says how many follow."""
    out = secret_scan.Findings()
    out.append("a.env: credential file name")
    out.omitted = 1

    assert secret_scan.refusal_summary(out) == "a.env: credential file name; and 1 more"


def test_an_allow_glob_matches_a_finding_path_whatever_its_diagnostic_says() -> None:
    """A diagnostic may itself hold ": ", so the path is matched as given, never cut
    back out of the finding text."""
    out = secret_scan.Findings(["environment/bad.tar"])

    secret_scan.add_finding(
        out, "environment/bad.tar", "unreadable archive (method gz: bad: header)"
    )

    assert out == []
    assert out.allowed == [
        "environment/bad.tar: unreadable archive (method gz: bad: header)"
    ]


def test_allow_globs_past_their_matching_budget_are_refused() -> None:
    """Long globs against many long finding paths could hold a worker for minutes;
    the matching work is charged, and past its budget the push is refused."""
    globs = ["*" + "a" * 96 + "b"] * secret_scan.MAX_ALLOW_GLOBS
    out = secret_scan.Findings(globs)
    matched = 0

    with pytest.raises(secret_scan.AllowWorkSpent):
        for index in range(5000):
            secret_scan.add_finding(out, f"{index}{'x' * 4090}.env", "credential")
            matched += 1

    # The budget, not the loop's end, stops it: under 1e9 / (4,096 x 6,272) paths.
    assert matched < 40
