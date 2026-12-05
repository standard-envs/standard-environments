"""The oracle: triage's golden ending with no model. It does what triage and its fixer do, through the plugin's own
code in `main`'s copy, so it reaches the world only through the plugin's clients, `git` and `gh`, as a run does."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from alert_triage._time import rfc3339
from alert_triage.alert import alert_for
from alert_triage.execute.finish import publish, report, review
from alert_triage.execute.fixer import REVIEWER_ENV
from alert_triage.execute.pr_body import FIXER_VERDICT, pr_body
from alert_triage.execute.worktree import commit_all, create_worktree
from alert_triage.layout import EVENT, REPO, TRIAGE
from alert_triage.monitoring import MonitoringClient
from alert_triage.monitoring.logs import LoggingClient, merge_continuations
from alert_triage.redact import redact
from alert_triage.targets import Target, branch_name, load_target
from alert_triage.triage.decision import TriageDecision, fix_title
from alert_triage.triage.gate import DECISION_FILE
from alert_triage.triage.tools import incident_window
from alert_triage.triage_run import AGENT_DIR, CODEX_WATCHER, WORK, take_run_file

#: The oracle's own call on how grave the alert is; no check reads it.
SEVERITY = "high"
#: The watcher's line when both of Codex's reviews of the head have finished.
CODEX_DONE = "CODEX_DONE"
#: How the fixer runs "the tests your change touches" (skill step 2) in the target, through its own uv project.
TEST_COMMAND = ("uv", "run", "--quiet", "pytest", "-q")
#: How the clone's environment is synced, which the target's hook runs its polling check in with `--no-sync`.
SYNC_COMMAND = ("uv", "sync", "--quiet")
#: The endings of the lockfiles pnpm and npm write, the only files among a fix's paths that hold the old copy.
LOCKFILE_ENDINGS = ("-lock.yaml", "-lock.json")
#: A Google Cloud Alerting mail's `log : <name>` line, used to filter Logging reads when present.
LOG_LINE = re.compile(r"^log\s*:\s*(\S+)", re.M)


@dataclass(frozen=True)
class Evidence:
    """Facts the oracle read from Cloud Monitoring and Cloud Logging for the alert."""

    alert_state: str = ""
    fired_again: bool = False
    error_line: str = ""
    cause: str = ""


def _log_filter(alert_text: str, start: datetime) -> str:
    """Logging filter for the alert: its named log when the mail gives one, else every entry from `start`."""
    # Review (gitar-bot, 2026-12-05), not changed: filtering Logging by `jsonPayload.message:<logger>` drops
    # Docker traceback continuation lines (only line 0 names the logger), breaking `merge_continuations`.
    if match := LOG_LINE.search(alert_text):
        # The name is one quoted literal: escape the two characters a Logging value reads (the fake's reader too).
        name = match.group(1).replace("\\", "\\\\").replace('"', '\\"')
        return f'logName:"{name}"'
    return f'timestamp>="{rfc3339(start)}"'


def _traceback_cause(message: str) -> str:
    """The first non-indented exception line after the last `Traceback` header in `message`, or empty."""
    lines = message.splitlines()
    headers = [i for i, line in enumerate(lines) if line.strip().startswith("Traceback (most recent call last):")]
    if not headers:
        return ""
    for line in lines[headers[-1] + 1 :]:
        if line.strip() and not line[:1].isspace():
            return line.strip()
    return ""


def read_alert(
    event: dict[str, Any],
    alert_ref: str,
    alert_text: str,
    run: dict[str, str],
    target: Target,
    case: dict[str, Any],
    *,
    monitoring: MonitoringClient | None = None,
    logs: LoggingClient | None = None,
) -> Evidence:
    """Read Monitoring and Logging via the plugin's clients on `incident_window` when `case` names a policy or
    logger."""
    if not any(key in case for key in ("policy", "logger")):
        return Evidence()
    received = event.get("received_at")
    if not received:
        return Evidence()
    start, end = incident_window(datetime.fromisoformat(received))
    alert_state, fired_again, error_line, cause = "", False, "", ""
    with contextlib.ExitStack() as stack:
        mon = monitoring or stack.enter_context(MonitoringClient(run["project"], token=lambda: run["google"]))
        opened = mon.alerts(opened_after=start)
        in_window = [a for a in opened if start <= a.open_time <= end]
        matched = next((a for a in in_window if a.name.rsplit("/", 1)[-1] == alert_ref), None)
        if matched is not None:
            alert_state = matched.state
            # Review (open-code-review, 2026-12-05), partial: `matched` clips to `[start, end]`, while `fired_again`
            # keeps post-window alerts in `opened`, matching `triage/tools.py`'s `AFTER_WINDOW` rule (STA-401).
            fired_again = any(a.policy_name == matched.policy_name and a.open_time > matched.open_time for a in opened)
        if logger := case.get("logger"):
            log_client = logs or stack.enter_context(LoggingClient(run["project"], token=lambda: run["google"]))
            entries = log_client.entries(_log_filter(alert_text, start), start=start, end=end)
            records = merge_continuations(entries, re.compile(target.log_record_start))
            picked = next((r for r in records if logger in r.message), None)
            if picked is not None:
                lines = [line.strip() for line in picked.message.splitlines() if line.strip()]
                error_line = redact(lines[0]) if lines else ""
                cause = redact(_traceback_cause(picked.message))
    return Evidence(alert_state=alert_state, fired_again=fired_again, error_line=error_line, cause=cause)


def decision(source: str, ref: str, case: dict[str, Any], *, evidence: Evidence | None = None) -> TriageDecision:
    """What triage concludes: real, fixer level L2, and affected paths; the reason leads with the alert."""
    paths = list(case["paths"])
    packages = [case["package"]] if "package" in case else []
    if "package" in case:
        lockfiles = [path for path in paths if path.endswith(LOCKFILE_ENDINGS)]
        detail = f"{case['package']} moves to its fixed version in {len(lockfiles)} lockfiles"
    else:
        subject = case.get("logger") or case.get("policy") or paths[0]
        detail = (
            f"{subject}: {evidence.cause}" if evidence and evidence.cause else f"{subject} fixed in {', '.join(paths)}"
        )
    # Review (local, 2026-12-05), not changed: single-step triage tasks never run the executor (`closing.py`), so
    # STA-410 keeps fixer level L2 and its `complexity.toml` signals so `route` and `check_level` accept every case.
    return TriageDecision(
        verdict="real",
        severity=SEVERITY,
        level="L2",
        signals=["several lockfiles", "transitive copies"],
        packages=packages,
        affected=paths,
        reason=f"{source} {ref}: {detail}",
    )


def summary(
    found: TriageDecision,
    source: str,
    case: dict[str, Any] | None = None,
    *,
    evidence: Evidence | None = None,
) -> str:
    """The triage report, with the sections the target's pull request body quotes."""
    facts = [f"- The alert names {pkg}. (source: the {source} mail)" for pkg in found.packages]
    for key in ("policy", "logger"):
        if case and key in case:
            facts.append(f"- The alert names {key} `{case[key]}`. (source: the {source} mail)")
    locked = [path for path in found.affected if path.endswith(LOCKFILE_ENDINGS)]
    facts += [f"- `{path}` holds a copy below the fixed version. (source: `{path}`)" for path in locked]
    if evidence and evidence.alert_state:
        recurred = "; policy fired again" if evidence.fired_again else ""
        facts.append(f"- Cloud Monitoring reports alert state `{evidence.alert_state}`{recurred}. (source: gcp_alerts)")
    if evidence and evidence.error_line:
        facts.append(f"- Logged error: `{evidence.error_line}`. (source: log_records)")
    if evidence and evidence.cause:
        facts.append(f"- Traceback cause: `{evidence.cause}`. (source: log_records)")
    if not facts:
        facts.append(
            f"- The alert affects {', '.join(f'`{path}`' for path in found.affected)}. (source: the {source} mail)"
        )
    surfaces = "\n".join(f"- `{path}`" for path in found.affected)
    route = f"{found.verdict}, {found.level} ({', '.join(found.signals)}): the fixer carries out the plan."
    sections = [f"## Summary\n\n{found.reason}.", "## Confirmed Facts\n\n" + "\n".join(facts)]
    return "\n\n".join([*sections, f"## Affected Surfaces\n\n{surfaces}", f"## Decision\n\n{route}"]) + "\n"


def touched_tests(patch: str) -> list[str]:
    """The `test_*.py` files a patch adds or changes; a deleted one is not run."""
    deleted = set(re.findall(r"^diff --git a/(.+) b/\1\ndeleted file mode", patch, re.M))
    changed = re.findall(r"^diff --git a/(.+) b/\1$", patch, re.M)
    return [path for path in changed if path not in deleted and re.fullmatch(r"(.*/)?test_[^/]*\.py", path)]


def carry_out(worktree: Path, patch: Path) -> None:
    """Apply the case's fix, sync the clone's environment for the target's hook whatever the fix touches, then run
    the tests it touches as the fixer's skill asks."""
    subprocess.run(["git", "apply", "--index", str(patch)], cwd=worktree, check=True)
    subprocess.run(list(SYNC_COMMAND), cwd=worktree, check=True)
    if tests := touched_tests(patch.read_text(encoding="utf-8")):
        subprocess.run([*TEST_COMMAND, *tests], cwd=worktree, check=True)


def main(argv: list[str] | None = None) -> int:
    """Triage the staged alert, carry out the case's fix as the fixer does, wait for Codex's reviews of the head,
    and end `ready` only when `finish report` finds GitHub clear, or `needs_you` on the expected gate failure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True, help="the case's oracle.json, its patch beside it")
    args = parser.parse_args(argv)
    home, case = Path(os.environ["HOME"]), json.loads(args.case.read_text())
    run = take_run_file(home)
    target = load_target(AGENT_DIR / "targets" / f"{run['target']}.toml")
    event = json.loads((args.inputs / EVENT).read_text())
    alert = alert_for(event)
    live = read_alert(event, alert.ref, alert.text, run, target, case)
    found = decision(event["source"], alert.ref, case, evidence=live)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / DECISION_FILE).write_text(found.model_dump_json(indent=1))
    evidence = summary(found, event["source"], case, evidence=live)
    (args.out / TRIAGE).write_text(evidence)
    branch, work = branch_name(target, event["source"], alert.ref), home / WORK
    worktree = create_worktree(home / REPO, work, branch, target)
    # Review (headless, 2026-12-03), not changed: Harbor's oracle agent runs solve.sh by its absolute container path
    # (`env_paths.solution_dir` joined with the script), so `$here`, and with it this patch path, is never relative.
    carry_out(worktree, args.case.parent / case["patch"])
    title = fix_title(found)
    commit_all(worktree, title)
    # The fixer's one subagent review, recorded before the first push as the target's hook asks; it found nothing.
    review(worktree, target, model=os.environ[f"{REVIEWER_ENV}MODEL"], findings=[])
    body = pr_body(target, report=evidence, alert=alert.text, validation=FIXER_VERDICT)
    log = work / "push.log"
    opened = publish(worktree, args.out, target=target, branch=branch, title=title, body=body, note="", log=log)
    if case.get("goal") == "needs_you":
        test = case["failing_test"]
        if (
            opened.state == "needs_you"
            and opened.note.startswith("the push failed:")
            and re.search(rf"^FAILED {re.escape(test)}(?:\s|$)", log.read_text(errors="replace"), re.M)
        ):
            ended = report(args.out, state="needs_you", rounds=0, note=f"The push failed on {test}.")
            print(f"solve: {ended.state} {ended.note}")
            return 0
        print(
            f"solve: expected the gate to refuse {test}; publish ended {opened.state}: {opened.note}", file=sys.stderr
        )
        return 1
    if opened.state != "opened" or opened.pr_url is None:
        print(f"solve: publish ended {opened.state}: {opened.note}", file=sys.stderr)
        return 1
    os.chdir(worktree)
    number = opened.pr_url.rsplit("/", 1)[1]
    # Review (headless, 2026-12-03), not changed: `publish` has already written the `opened` outcome, so a watcher that
    # never ends leaves that outcome, and the trial's agent timeout is the deadline; a second, unmeasured one is a cap
    # Code rule 12 refuses.
    watched = subprocess.run([str(CODEX_WATCHER), target.repo, number], capture_output=True, text=True, check=True)
    line = watched.stdout.splitlines()[0] if watched.stdout else ""
    if not line.startswith(CODEX_DONE):
        report(args.out, state="needs_you", rounds=0, note=f"Codex's reviews did not finish: {line}")
        print(f"solve: {line}", file=sys.stderr)
        return 1
    ended = report(args.out, state="ready", rounds=1, note=line)
    print(f"solve: {ended.state} {opened.pr_url} {ended.note}")
    return 0 if ended.state == "ready" else 1


if __name__ == "__main__":
    sys.exit(main())
