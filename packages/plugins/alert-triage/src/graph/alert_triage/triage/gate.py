"""The code half of the triage gate: what can be checked without a model.
Spike S7: a model grader added requirements, so sources, locked copies and the level are checked here."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from ..layout import TRIAGE
from .decision import TriageDecision
from .policy import Policy

DECISION_FILE = "decision.json"
LOCKED_COPIES_FILE = "evidence/locked-copies.json"
URL_CHECKS_FILE = "evidence/url-checks.json"
#: Each Google Cloud alert `gcp_alerts` listed, by its name: state, open and close time.
GCP_ALERTS_FILE = "evidence/gcp-alerts.json"
#: The Error Reporting group `error_group` read, by its resource name: status, counts and events.
ERROR_GROUPS_FILE = "evidence/error-groups.json"
#: The state of the one row a policy seen in the window leaves there when it fired again after.
AFTER_WINDOW = "FIRED_AGAIN_AFTER_WINDOW"
GHSA_ID = re.compile(r"\bghsa(-[0-9a-z]{4}){3}\b", re.I)


@dataclass(frozen=True)
class Check:
    """One criterion's verdict; `gap` says what to fix when it failed."""

    passed: bool
    gap: str | None = None


def section(markdown: str, name: str) -> str:
    """Return the text under one `## ` heading, empty when the heading is missing."""
    found = re.search(rf"^## {re.escape(name)}[ \t]*$(.*?)(?=^## |\Z)", markdown, re.M | re.S)
    return found.group(1) if found else ""


def check_sources(markdown: str) -> Check:
    """Check that every bullet under Confirmed Facts ends with a `(source: ...)`."""
    lines = section(markdown, "Confirmed Facts").splitlines()
    bullets = [line.strip() for line in lines if re.match(r"\s*([-*]|\d+\.)\s", line)]
    if not bullets:
        return Check(False, "## Confirmed Facts has no bullets")
    bad = [b for b in bullets if not re.search(r"\(source: [^)]+\)\s*\.?\s*$", b)]
    gaps = "; ".join(f"no trailing (source: ...): {b[:90]}" for b in bad)
    return Check(not bad, gaps or None)


def check_locked_copies(markdown: str, scans: dict[str, list[dict[str, object]]], packages: list[str]) -> Check:
    """Check each named package was scanned, and each copy has its line, marked `vulnerable` where OSV says so."""
    surfaces = section(markdown, "Affected Surfaces").splitlines()
    gaps = [f"locked_copies was not called for {name}" for name in packages if name not in scans]
    for row in (row for rows in scans.values() for row in rows):
        path, version = str(row["path"]), str(row["version"])
        pattern = rf"(?<![\d.]){re.escape(version)}(?![\d.])"
        lines = [line.lower() for line in surfaces if path in line and re.search(pattern, line)]
        if not lines:
            gaps.append(f"no line names {path} and {version}")
        elif row["vulnerable"] and not any("vulnerable" in line and "not vulnerable" not in line for line in lines):
            gaps.append(f"{path} {version} should read `vulnerable`")
        # OSV lacked grpcio's GHSA-2xm2-c8xx-p9vh (2026-12-08), so a copy it clears may still be vulnerable.
        # Review (Codex, 2026-12-08): no check that the GHSA is real. The grader this feeds never stops a run, and a
        # publisher who ships a bad release can publish a matching advisory.
        elif not row["vulnerable"] and not any(
            "not vulnerable" in line or ("vulnerable" in line and GHSA_ID.search(line)) for line in lines
        ):
            gaps.append(f"{path} {version} should read `not vulnerable`, or `vulnerable` with its GHSA ID")
    return Check(not gaps, "; ".join(gaps) or None)


def check_level(markdown: str, decision: TriageDecision | None, policy: Policy) -> Check:
    """Check that the signals belong to the level, and ## Decision matches what was recorded."""
    if decision is None:
        return Check(False, "record_decision was not called")
    decided = section(markdown, "Decision")
    gaps = []
    wrong = [s for s in decision.signals if s not in policy.levels[decision.level].signals]
    if wrong:
        gaps.append(f"signals not listed under {decision.level}: {wrong}")
    gaps += [f"## Decision does not name {name}" for name in (decision.verdict, decision.level) if name not in decided]
    unquoted = [signal for signal in decision.signals if signal not in decided]
    if unquoted:
        gaps.append(f"## Decision does not quote {unquoted}")
    return Check(not gaps, "; ".join(gaps) or None)


def read_decision(run_dir: Path) -> TriageDecision | None:
    """Read the decision the agent last recorded, if any."""
    path = run_dir / DECISION_FILE
    return TriageDecision.model_validate_json(path.read_text()) if path.exists() else None


def read_plan(run_dir: Path) -> str:
    """Return ## Plan from /SUMMARY.md: the plan that was graded is the one carried out."""
    return section((run_dir / TRIAGE).read_text(), "Plan").strip()


def run_checks(run_dir: Path, policy: Policy) -> dict[str, Check]:
    """Check a run's /SUMMARY.md against its recorded decision and locked-copy evidence."""
    triage = run_dir / TRIAGE
    markdown = triage.read_text() if triage.exists() else ""
    evidence = run_dir / LOCKED_COPIES_FILE
    scans = json.loads(evidence.read_text()) if evidence.exists() else {}
    decision = read_decision(run_dir)
    return {
        "sources": check_sources(markdown),
        "locked_copies": check_locked_copies(markdown, scans, decision.packages if decision else []),
        "level": check_level(markdown, decision, policy),
    }
