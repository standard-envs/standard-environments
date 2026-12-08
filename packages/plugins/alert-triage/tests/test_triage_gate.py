import json

from alert_triage.triage.decision import TriageDecision
from alert_triage.triage.gate import (
    check_level,
    check_locked_copies,
    check_sources,
    read_plan,
    run_checks,
)
from alert_triage.triage.policy import load_policy
from at_support import GRAPH

POLICY = load_policy(GRAPH / "policy/complexity.toml")
GOOD = """## Confirmed Facts

- Package: undici. (source: email)
- Newest advisories: (source: locked_copies)

## Affected Surfaces

- web/pnpm-lock.yaml, locked 7.30.0: vulnerable (source: locked_copies)
- web/pnpm-lock.yaml, locked 8.12.3: not vulnerable (source: locked_copies)

## Decision

real, L2. Signals: "several lockfiles", "two majors".

## Plan

1. Pin undici 7.x to 7.30.1 in web/package.json.
"""
ROWS = [
    {"path": "web/pnpm-lock.yaml", "version": "7.30.0", "vulnerable": True},
    {"path": "web/pnpm-lock.yaml", "version": "8.12.3", "vulnerable": False},
]
SCANS = {"undici": ROWS}


def _decision(
    level: str = "L2",
    signals: tuple[str, ...] = ("several lockfiles",),
    verdict: str = "real",
    packages: tuple[str, ...] = ("undici",),
):
    """A triage decision for undici with the given level, signals, verdict and packages."""
    return TriageDecision(
        verdict=verdict,
        severity="critical",
        level=level,
        signals=list(signals),
        packages=list(packages),
        affected=["web/pnpm-lock.yaml"],
        reason="Two copies.",
    )


def test_sources_pass_when_every_bullet_ends_with_one():
    """Sources pass when every bullet ends with one."""
    assert check_sources(GOOD).passed


def test_a_lead_in_bullet_with_no_source_fails():
    """A lead in bullet with no source fails."""
    check = check_sources("## Confirmed Facts\n\n- Newest advisories:\n- Pkg (source: email)\n")
    assert not check.passed
    assert "Newest advisories" in check.gap


def test_no_bullets_fails():
    """No bullets fails."""
    assert not check_sources("## Summary\n").passed


def test_locked_copies_pass_when_each_line_matches_the_evidence():
    """Locked copies pass when each line matches the evidence."""
    assert check_locked_copies(GOOD, SCANS, ["undici"]).passed


def test_a_missing_copy_fails():
    """A missing copy fails."""
    rows = [*ROWS, {"path": "landing/pnpm-lock.yaml", "version": "7.29.1", "vulnerable": True}]
    gap = check_locked_copies(GOOD, {"undici": rows}, ["undici"]).gap
    assert "landing/pnpm-lock.yaml and 7.29.1" in gap


def test_a_copy_marked_the_wrong_way_fails():
    """A copy marked the wrong way fails."""
    wrong = GOOD.replace("7.30.0: vulnerable", "7.30.0: not vulnerable")
    assert "should read `vulnerable`" in check_locked_copies(wrong, SCANS, ["undici"]).gap


def test_a_copy_osv_clears_may_be_marked_vulnerable():
    """A copy OSV clears may be marked vulnerable by an advisory it names, which OSV can lack."""
    named = GOOD.replace("8.12.3: not vulnerable", "8.12.3: vulnerable by GHSA-2xm2-c8xx-p9vh")
    assert check_locked_copies(named, SCANS, ["undici"]).passed
    unnamed = GOOD.replace("8.12.3: not vulnerable", "8.12.3: vulnerable, GHSA-ID unknown")
    assert "with its GHSA ID" in (check_locked_copies(unnamed, SCANS, ["undici"]).gap or "")


def test_a_copy_marked_neither_way_fails():
    """A copy marked neither way fails."""
    unmarked = GOOD.replace("8.12.3: not vulnerable", "8.12.3")
    assert "8.12.3 should read" in check_locked_copies(unmarked, SCANS, ["undici"]).gap


def test_a_version_inside_a_longer_one_does_not_count():
    """A version inside a longer one does not count."""
    rows = [{"path": "web/pnpm-lock.yaml", "version": "7.30", "vulnerable": True}]
    assert not check_locked_copies(GOOD, {"undici": rows}, ["undici"]).passed


def test_a_gcp_alert_has_no_copies_to_check():
    """A gcp alert has no copies to check."""
    assert check_locked_copies("## Summary\n", {}, []).passed


def test_a_package_the_decision_names_that_was_never_scanned_fails():
    """A package the decision names that was never scanned fails."""
    check = check_locked_copies(GOOD, SCANS, ["undici", "sharp"])
    assert check.gap == "locked_copies was not called for sharp"


def test_a_scan_that_found_no_copies_counts_as_scanned():
    """A scan that found no copies counts as scanned."""
    assert check_locked_copies("## Summary\n", {"sharp": []}, ["sharp"]).passed


def test_the_level_passes_when_named_and_quoted():
    """The level passes when named and quoted."""
    assert check_level(GOOD, _decision(), POLICY).passed


def test_a_signal_from_another_level_fails():
    # Haiku returned L1 citing L0's "fixed version already locked" (live run, 2026-11-05).
    """A signal from another level fails."""
    check = check_level(GOOD, _decision("L2", ("fixed version already locked",)), POLICY)
    assert "signals not listed under L2" in check.gap


def test_a_recorded_signal_the_report_does_not_quote_fails():
    """A recorded signal the report does not quote fails."""
    wrong = GOOD.replace('"several lockfiles", ', "")
    check = check_level(wrong, _decision(), POLICY)
    assert check.gap == "## Decision does not quote ['several lockfiles']"


def test_a_report_that_does_not_name_the_recorded_verdict_fails():
    """A report that does not name the recorded verdict fails."""
    check = check_level(GOOD, _decision(verdict="already_fixed"), POLICY)
    assert check.gap == "## Decision does not name already_fixed"


def test_no_recorded_decision_fails():
    """No recorded decision fails."""
    assert "record_decision" in check_level(GOOD, None, POLICY).gap


def test_run_checks_reads_the_runs_files(run_dir):
    """Run checks reads the runs files."""
    (run_dir / "SUMMARY.md").write_text(GOOD)
    (run_dir / "decision.json").write_text(_decision().model_dump_json())
    (run_dir / "evidence").mkdir()
    (run_dir / "evidence/locked-copies.json").write_text(json.dumps(SCANS))
    assert all(check.passed for check in run_checks(run_dir, POLICY).values())


def test_run_checks_fails_a_named_package_when_no_evidence_exists(run_dir):
    """Run checks fails a named package when no evidence exists."""
    (run_dir / "SUMMARY.md").write_text(GOOD)
    (run_dir / "decision.json").write_text(_decision().model_dump_json())
    assert not run_checks(run_dir, POLICY)["locked_copies"].passed


def test_the_plan_to_carry_out_is_the_graded_report_section(run_dir):
    """The plan to carry out is the graded report section."""
    (run_dir / "SUMMARY.md").write_text(GOOD)
    assert read_plan(run_dir) == "1. Pin undici 7.x to 7.30.1 in web/package.json."
