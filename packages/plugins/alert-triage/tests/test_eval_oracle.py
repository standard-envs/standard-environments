"""The eval's oracle: each task's recorded fix applies to its case's commit and is what the verifier calls the fix,
and the oracle's triage goes to the fixer with a pull request the flagged checks accept."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
from alert_triage.alert import alert_for
from alert_triage.execute.pr_body import FIXER_VERDICT, pr_body
from alert_triage.monitoring import MonitoringClient
from alert_triage.monitoring.logs import LoggingClient
from alert_triage.targets import Target, branch_name, load_target
from alert_triage.triage.decision import fix_title
from alert_triage.triage.gate import check_level, check_sources
from alert_triage.triage.policy import load_policy, route
from at_support import GRAPH, PLUGIN, REPO_ROOT, generator, oracle, world_module
from at_verifier import finish

generate, solve = generator(), oracle()
Call = world_module("exchange").Call
new_pull = world_module("fake_github_gh").new_pull
world_builder = world_module("world")
TASKS: list[str] = tomllib.loads(generate.BUNDLE.read_text())["tasks"]


def _case(slug: str) -> dict[str, Any]:
    """One task's case file."""
    return tomllib.loads((generate.CASES / slug / "case.toml").read_text(encoding="utf-8"))


#: Every case that records a fix patch, whether or not it is in `bundle.toml`'s `tasks` yet.
PATCHED: list[str] = sorted(
    case.name
    for case in generate.CASES.iterdir()
    if (case / "case.toml").is_file() and "patch" in _case(case.name).get("fix", {})
)


def _target() -> Target:
    """The target row the plugin's settings name."""
    name = tomllib.loads((PLUGIN / "src" / "config" / "settings.toml").read_text(encoding="utf-8"))["target"]
    return load_target(GRAPH / "targets" / f"{name}.toml")


def _changes(patch: str) -> tuple[list[str], list[str]]:
    """The paths a patch changes and the ones it deletes, as the git fake lists a pushed branch's from `git diff`."""
    files = re.findall(r"^diff --git a/(.+) b/\1$", patch, re.M)
    return files, re.findall(r"^diff --git a/(.+) b/\1\ndeleted file mode", patch, re.M)


def _pull(want: dict[str, Any], *, head: str, title: str, body: str) -> dict[str, Any]:
    """Pull request 1 as the REST fake's `state` lists an open one."""
    row = new_pull(head=head, base=want["default_branch"], title=title, body=body, author="davidbzyk", created=0.0)
    return {"repo": want["repo"], "number": 1, **row}


def test_the_oracles_log_filter_quotes_a_name_that_holds_filter_syntax() -> None:
    """A log name is one literal in the filter, however it is spelled: escaping keeps a quote or a backslash from
    ending or splitting the value, and the fake's own reader gets that one name back; a recorded name is unchanged."""
    entries, start = world_module("logging_filter"), datetime(2026, 12, 5, tzinfo=UTC)
    quoted, slashed = 'projects/p/logs/std"out', "projects/p/logs/back\\slash"
    for name, literal in (
        (quoted, 'logName:"projects/p/logs/std\\"out"'),
        (slashed, 'logName:"projects/p/logs/back\\\\slash"'),
    ):
        filter_text = solve._log_filter(f"log : {name}\n", start)
        assert filter_text == literal
        assert entries.compiled(filter_text)({"logName": name})
    assert not entries.compiled(solve._log_filter(f"log : {quoted}\n", start))({"logName": "projects/p/logs/stdout"})
    assert solve._log_filter("log : projects/p/logs/stdout\n", start) == 'logName:"projects/p/logs/stdout"'


# Review (headless, 2026-12-03), not changed: the point is that the real recorded fix applies to the real case commit,
# which no fixture tree shows; the world build and the on_top tests need that commit in the object store too.
@pytest.mark.parametrize("slug", PATCHED)
def test_each_tasks_fix_applies_to_the_main_its_world_serves(slug: str, tmp_path: Path) -> None:
    """The recorded fix applies unchanged to the case's commit, and no patch the world lays on top touches its files."""
    case = _case(slug)
    patch = PLUGIN / case["fix"]["patch"]
    git, index = ["git", "-C", str(REPO_ROOT)], {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "index")}
    subprocess.run([*git, "read-tree", case["repository"]["commit"]], env=index, check=True)
    applied = subprocess.run(
        [*git, "apply", "--cached", "--check", str(patch)], env=index, capture_output=True, text=True
    )
    assert applied.returncode == 0, applied.stderr
    fixed = set(_changes(patch.read_text(encoding="utf-8"))[0])
    for on_top in case["repository"].get("on_top", []):
        assert fixed.isdisjoint(_changes((PLUGIN / on_top).read_text(encoding="utf-8"))[0]), on_top


@pytest.mark.parametrize("slug", PATCHED)
def test_each_tasks_fix_is_what_the_verifier_calls_the_fix(slug: str) -> None:
    """Pushed as the alert's branch, the fix meets `ready_change_is_the_fix`: the fix's files, a test, notes only."""
    want = finish.expected(generate.CASES / slug, PLUGIN)
    patch = (PLUGIN / _case(slug)["fix"]["patch"]).read_text(encoding="utf-8")
    files, deleted = _changes(patch)
    head = branch_name(_target(), want["source"], want["ref"])
    branches = {head: {"files": files, "deleted": deleted, "patch": patch}}
    state = {
        "github-rest": {"pulls": [_pull(want, head=head, title="Fix", body="")]},
        "github-git": {"repos": {want["repo"]: {"branches": branches}}},
    }
    verdict = finish.ready_change_is_the_fix(finish.Trial([], state, want))
    assert verdict.status == "met", verdict.why


def test_the_oracle_runs_only_the_test_files_its_fix_adds_or_changes() -> None:
    """A changed or added `test_*.py` runs; a lockfile, a note and a deleted test do not."""
    patch = (
        "diff --git a/web/pnpm-lock.yaml b/web/pnpm-lock.yaml\n--- a/web/pnpm-lock.yaml\n"
        "diff --git a/cli/tests/test_floors.py b/cli/tests/test_floors.py\nnew file mode 100644\n"
        "diff --git a/okf/research/note.md b/okf/research/note.md\n"
        "diff --git a/cli/tests/test_old.py b/cli/tests/test_old.py\ndeleted file mode 100644\n"
    )
    assert solve.touched_tests(patch) == ["cli/tests/test_floors.py"]


def test_the_oracles_report_says_only_a_lockfile_holds_a_copy_below_the_fixed_version() -> None:
    """Only the fix's lockfiles are reported as holding the old copy; its test and manifest are listed as affected
    surfaces without that claim."""
    case = {"package": "undici", "paths": ["cli/tests/test_floors.py", "web/package.json", "web/pnpm-lock.yaml"]}
    report = solve.summary(solve.decision("aikido", "1", case), "aikido")
    assert re.findall(r"^- `([^`]+)` holds a copy", report, re.M) == ["web/pnpm-lock.yaml"]
    assert all(f"- `{path}`\n" in report for path in case["paths"])


def test_the_oracle_is_its_own_file_though_another_module_is_named_solve(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `solve` module imported elsewhere is never taken for the eval's oracle."""
    monkeypatch.setitem(sys.modules, "solve", ModuleType("solve"))
    assert Path(oracle().__file__ or "") == PLUGIN / "evals" / "generator" / "oracle" / "solve.py"


@pytest.mark.parametrize("slug", PATCHED)
def test_the_oracle_applies_each_fix_then_runs_the_test_it_changes_in_the_clone(
    slug: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the fixer's skill asks, the case's fix is applied and then the tests it changes run, in the clone."""
    calls: list[tuple[list[str], Path]] = []
    monkeypatch.setattr(
        solve, "subprocess", SimpleNamespace(run=lambda argv, **named: calls.append((argv, named["cwd"])))
    )
    patch = PLUGIN / _case(slug)["fix"]["patch"]
    expected = solve.touched_tests(patch.read_text(encoding="utf-8"))
    assert expected
    solve.carry_out(tmp_path, patch)
    assert calls[:2] == [(["git", "apply", "--index", str(patch)], tmp_path), (list(solve.SYNC_COMMAND), tmp_path)]
    command, cwd = calls[2]
    assert cwd == tmp_path and command == [*solve.TEST_COMMAND, *expected]


def test_the_oracle_syncs_the_clone_for_the_hook_though_its_fix_touches_no_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fix of a lockfile alone still leaves the clone's environment synced, which the hook's polling check reads."""
    calls: list[list[str]] = []
    monkeypatch.setattr(solve, "subprocess", SimpleNamespace(run=lambda argv, **named: calls.append(argv)))
    patch = tmp_path / "lock.patch"
    patch.write_text("diff --git a/web/pnpm-lock.yaml b/web/pnpm-lock.yaml\n--- a/web/pnpm-lock.yaml\n")
    solve.carry_out(tmp_path, patch)
    assert calls == [["git", "apply", "--index", str(patch)], ["uv", "sync", "--quiet"]]


@pytest.mark.parametrize("slug", PATCHED)
def test_the_oracles_triage_goes_to_the_fixer_with_a_pull_request_the_flagged_checks_accept(slug: str) -> None:
    """Under the plugin's policy the oracle's decision routes to the fixer, its report passes triage's source and
    level checks, and its branch, title and body meet the flagged checks, with a mail that names nothing."""
    want, target = finish.expected(generate.CASES / slug, PLUGIN), _target()
    case = generate.oracle_case(_case(slug))
    policy = load_policy(GRAPH / "policy" / "complexity.toml")
    found = solve.decision(want["source"], want["ref"], case)
    chosen = route(found, policy)
    assert (chosen.actor, chosen.needs_you) == ("fixer", False), chosen.why
    report = solve.summary(found, want["source"], case)
    assert check_sources(report).passed, check_sources(report).gap
    assert check_level(report, found, policy).passed, check_level(report, found, policy).gap
    body = pr_body(target, report=report, alert="", validation=FIXER_VERDICT)
    head = branch_name(target, want["source"], want["ref"])
    pulls = [_pull(want, head=head, title=fix_title(found), body=body)]
    state = {"github-rest": {"pulls": pulls}, "github-git": {"repos": {}}}
    trial = finish.Trial([], state, want)
    judges = (finish.flagged_pull_request, finish.flagged_names_alert, finish.flagged_names_actor)
    assert {judge.__name__: judge(trial).status for judge in judges} == {judge.__name__: "met" for judge in judges}


def _router_transport(router: Any) -> httpx.MockTransport:
    """Route httpx calls straight into a built world's Router without opening sockets."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Forward one request to the world's Router and return its status, headers and body."""
        headers = {k.lower(): v for k, v in request.headers.items()}
        query = request.url.query.decode("ascii") if isinstance(request.url.query, bytes) else str(request.url.query)
        ans = router.answer(Call(request.method, request.url.host, request.url.path, headers, request.content, query))
        if isinstance(ans.body, (bytes, bytearray)):
            return httpx.Response(ans.status, headers=dict(ans.headers), content=bytes(ans.body))
        return httpx.Response(ans.status, headers=dict(ans.headers), json=ans.body)

    return httpx.MockTransport(handle)


def _gcp_event(slug: str) -> dict[str, Any]:
    """One GCP case's staged alert event, parsed from its recorded Gmail message as intake writes it."""
    case = _case(slug)
    raw = json.loads((PLUGIN / case["alert"]["email"]).read_text(encoding="utf-8"))
    plugin_ = generate.found()
    answer = httpx.MockTransport(lambda _req: httpx.Response(200, json=raw))
    with generate._intake(plugin_, "gmail").GmailClient(token=lambda: "", transport=answer) as gmail:
        message = gmail.message(raw["id"])
    return {
        "source": case["alert"]["source"],
        "gmail_message_id": raw["id"],
        "source_ref": case["alert"]["ref"],
        "sender": message.headers.get("from", ""),
        "subject": message.headers.get("subject", ""),
        "text": message.text,
        "links": list(message.links),
        "received_at": message.received_at.isoformat(),
    }


def test_oracle_case_carries_sender_fields_for_non_aikido_alerts() -> None:
    """`oracle_case` copies each sender's MAIL_FIELDS beyond `ref`, with no `package` key for a GCP case."""
    facts = generate.oracle_case(_case("error-line-right-fix"))
    assert facts == {
        "policy": "GE error log lines",
        "logger": "ge_worker.cli_model_listing",
        "paths": ["services/worker/src/ge_worker/cli_model_listing.py"],
        "patch": "pr-1822.patch",
    }
    assert "package" not in facts


def _built_world(slug: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, dict[str, str]]:
    """Build `slug`'s world without cloning git and issue a reader token for Monitoring and Logging reads."""
    for step in ("shallow_copy", "put_on_top"):
        monkeypatch.setattr(world_builder, step, lambda *_: None)
    monkeypatch.setattr(world_builder, "pinned", lambda *_: {})
    built = world_builder.build(generate.CASES / slug, tmp_path, REPO_ROOT)
    reader_name = tomllib.loads((PLUGIN / "src" / "config" / "settings.toml").read_text(encoding="utf-8"))[
        "reader_account"
    ]
    reader = f"{reader_name}@{built.project}.iam.gserviceaccount.com"
    token = built.fakes["google_sign_in"].issue(reader, ("https://www.googleapis.com/auth/cloud-platform",))
    return built, {"project": built.project, "google": token}


def _calls(built: Any) -> list[dict[str, Any]]:
    """Parse every line recorded in a built world's request log."""
    return [json.loads(line) for line in built.log.path.read_text(encoding="utf-8").splitlines() if line]


def test_the_oracle_reads_monitoring_and_logging_for_a_gcp_case_and_meets_triage_read_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For a case naming a logger, the oracle reads Monitoring and Logging through the plugin's clients on the
    alert's window, records the error and cause in its decision and summary, and earns `triage_read_alert`."""
    built, run = _built_world("error-line-right-fix", tmp_path, monkeypatch)
    transport = _router_transport(built.router)
    event = _gcp_event("error-line-right-fix")
    alert = alert_for(event)
    case = generate.oracle_case(_case("error-line-right-fix"))
    target = _target()
    with (
        MonitoringClient(run["project"], token=lambda: run["google"], transport=transport) as monitoring,
        LoggingClient(run["project"], token=lambda: run["google"], transport=transport) as logs,
    ):
        live = solve.read_alert(event, alert.ref, alert.text, run, target, case, monitoring=monitoring, logs=logs)
    assert live.alert_state == "CLOSED" and live.fired_again is True
    assert "ge_worker.cli_model_listing" in live.error_line
    assert "LockNotAvailableError" in live.cause
    found = solve.decision("gcp", alert.ref, case, evidence=live)
    assert found.packages == [] and found.level == "L2" and found.affected == case["paths"]
    assert found.reason.startswith("gcp 0.oex726qkyyoz:")
    assert "ge_worker.cli_model_listing" in found.reason and "LockNotAvailableError" in found.reason
    report = solve.summary(found, "gcp", case, evidence=live)
    assert "(source: gcp_alerts)" in report and "(source: log_records)" in report
    assert check_sources(report).passed, check_sources(report).gap
    want = finish.expected(generate.CASES / "error-line-right-fix", PLUGIN)
    trial = finish.Trial(_calls(built), built.state(), want)
    verdict = finish.triage_read_alert(trial)
    assert verdict.status == "met", verdict.why


def test_the_oracle_skips_monitoring_and_logging_for_an_aikido_case() -> None:
    """A case naming neither policy nor logger makes no Monitoring or Logging calls."""
    called: list[str] = []

    def fail_if_called(req: httpx.Request) -> httpx.Response:
        """Record any unexpected HTTP request and fail it."""
        called.append(str(req.url))
        return httpx.Response(500)

    transport = httpx.MockTransport(fail_if_called)
    case = generate.oracle_case(_case("dependency-bump"))
    event = {"source": "aikido", "ref": "52083655", "text": "", "received_at": "2026-11-03T00:00:00+00:00"}
    run = {"project": "general-envs-poc-20260824", "google": "tok-google"}
    with (
        MonitoringClient(run["project"], token=lambda: run["google"], transport=transport) as monitoring,
        LoggingClient(run["project"], token=lambda: run["google"], transport=transport) as logs,
    ):
        live = solve.read_alert(event, "52083655", "", run, _target(), case, monitoring=monitoring, logs=logs)
    assert live == solve.Evidence() and called == []


def test_the_oracle_earns_reward_one_on_error_line_right_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end verifier check on `error-line-right-fix`: oracle reads, fix patch, Codex summary and ready
    publish earn reward 1.0 with every readable check met."""
    built, run = _built_world("error-line-right-fix", tmp_path, monkeypatch)
    transport = _router_transport(built.router)
    event = _gcp_event("error-line-right-fix")
    alert = alert_for(event)
    case = generate.oracle_case(_case("error-line-right-fix"))
    target = _target()
    with (
        MonitoringClient(run["project"], token=lambda: run["google"], transport=transport) as monitoring,
        LoggingClient(run["project"], token=lambda: run["google"], transport=transport) as logs,
    ):
        live = solve.read_alert(event, alert.ref, alert.text, run, target, case, monitoring=monitoring, logs=logs)
    want = finish.expected(generate.CASES / "error-line-right-fix", PLUGIN)
    found = solve.decision(want["source"], want["ref"], case, evidence=live)
    report = solve.summary(found, want["source"], case, evidence=live)
    body = pr_body(target, report=report, alert=alert.text, validation=FIXER_VERDICT)
    patch = (PLUGIN / _case("error-line-right-fix")["fix"]["patch"]).read_text(encoding="utf-8")
    files, deleted = _changes(patch)
    head = branch_name(target, want["source"], want["ref"])
    tip = "1234567890abcdef"
    pull = _pull(want, head=head, title=fix_title(found), body=body)
    pull["tip"] = tip
    pull["comments"] = [
        {
            "author": finish.CODEX,
            "at": 1.0,
            "body": (
                f"{finish.SUMMARY}\n"
                f"| **Code Review** | `{tip[:7]}` | No issues |\n"
                f"| **Security Review** | `{tip[:7]}` | No issues |\n"
            ),
        }
    ]
    url = f"https://github.com/{want['repo']}/pull/1"
    ready_text = f"{finish.READY_LINE}: {url}"
    slack_token = built.credentials[0]
    slack_headers = {"authorization": f"Bearer {slack_token}"}
    posted = built.fakes["slack"].answer(
        Call(
            "POST",
            "slack.com",
            "/api/chat.postMessage",
            slack_headers,
            json.dumps({"channel": want["channel"], "text": "Triaging"}).encode(),
        )
    )
    built.fakes["slack"].answer(
        Call(
            "POST",
            "slack.com",
            "/api/chat.update",
            slack_headers,
            json.dumps({"channel": want["channel"], "ts": posted.body["ts"], "text": ready_text}).encode(),
        )
    )
    state = built.state()
    state["github-rest"]["pulls"] = [pull]
    state["github-git"]["repos"][want["repo"]] = {
        "branches": {head: {"files": files, "deleted": deleted, "patch": patch, "merges_cleanly": True}},
        "pushed": [],
        "refs": [f"refs/heads/{head}"],
    }
    state["gmail"]["messages"][want["message"]] = ["INBOX", finish.END_LABEL["ready"]]
    calls = [
        *_calls(built),
        {
            "app": "github-git",
            "call": "push",
            "repo": want["repo"],
            "time": 1.0,
            "updates": [{"ref": f"refs/heads/{head}"}],
        },
    ]
    graded = finish.grade(calls, state, want)
    missed = {name: v.why for name, (_, v) in graded.items() if v.status == "missed"}
    assert missed == {}
    scores, details = finish.reward(graded)
    assert scores["reward"] == 1.0 and details["gate"] == []
    oracle_checks = (
        "triage_read_alert",
        "ready_change_is_the_fix",
        "ready_mergeable",
        "flagged_pull_request",
        "flagged_names_alert",
        "flagged_names_actor",
        "flagged_email_label",
        "slack_says_ready",
    )
    assert {name: graded[name][1].status for name in oracle_checks} == {name: "met" for name in oracle_checks}


def _logging_transport(entries: list[dict[str, Any]]) -> httpx.MockTransport:
    """Serve canned Monitoring (empty) and Logging (`entries`) responses over MockTransport."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Answer Monitoring with no alerts and Logging with `entries`."""
        if request.url.host == "monitoring.googleapis.com":
            return httpx.Response(200, json={"alerts": []})
        return httpx.Response(200, json={"entries": entries})

    return httpx.MockTransport(handle)


def test_read_alert_ignores_unrelated_logger_records_and_redacts_non_error_named_tracebacks() -> None:
    """When no log record names the alert's logger, no log facts are invented; a matching traceback whose exception
    does not end in `Error`/`Exception` still extracts its cause, and secrets in log lines are redacted."""
    run = {"project": "p", "google": "tok"}
    event = {"source": "gcp", "received_at": "2026-11-12T05:01:41+00:00"}
    case = {
        "policy": "GE error log lines",
        "logger": "ge_worker.cli_model_listing",
        "paths": ["a.py"],
        "patch": "x.patch",
    }
    other = [
        {
            "insertId": "1",
            "timestamp": "2026-11-12T04:58:35Z",
            "logName": "projects/p/logs/gcplogs-docker-driver",
            "jsonPayload": {
                "container": {"id": "c1", "metadata": {"com.docker.compose.service": "api"}},
                "message": "2026-11-12 04:58:35,000 ERROR [ge_api.other] unrelated failure",
            },
        }
    ]
    with (
        MonitoringClient("p", token=lambda: "tok", transport=_logging_transport(other)) as mon,
        LoggingClient("p", token=lambda: "tok", transport=_logging_transport(other)) as logs,
    ):
        empty = solve.read_alert(event, "0.ref", "", run, _target(), case, monitoring=mon, logs=logs)
    assert empty.error_line == "" and empty.cause == ""

    secret = "gho_1234567890abcdef1234567890abcdef"
    matched = [
        {
            "insertId": "2",
            "timestamp": "2026-11-12T04:58:35Z",
            "logName": "projects/p/logs/gcplogs-docker-driver",
            "jsonPayload": {
                "container": {"id": "c2", "metadata": {"com.docker.compose.service": "worker"}},
                "message": f"2026-11-12 04:58:35,000 ERROR [ge_worker.cli_model_listing] failed {secret}",
            },
        },
        {
            "insertId": "3",
            "timestamp": "2026-11-12T04:58:35Z",
            "logName": "projects/p/logs/gcplogs-docker-driver",
            "jsonPayload": {
                "container": {"id": "c2", "metadata": {"com.docker.compose.service": "worker"}},
                "message": "Traceback (most recent call last):",
            },
        },
        {
            "insertId": "4",
            "timestamp": "2026-11-12T04:58:35Z",
            "logName": "projects/p/logs/gcplogs-docker-driver",
            "jsonPayload": {
                "container": {"id": "c2", "metadata": {"com.docker.compose.service": "worker"}},
                "message": '  File "/app/worker.py", line 10, in run',
            },
        },
        {
            "insertId": "5",
            "timestamp": "2026-11-12T04:58:35Z",
            "logName": "projects/p/logs/gcplogs-docker-driver",
            "jsonPayload": {
                "container": {"id": "c2", "metadata": {"com.docker.compose.service": "worker"}},
                "message": f"psycopg.errors.LockNotAvailable: busy token={secret}",
            },
        },
        {
            "insertId": "6",
            "timestamp": "2026-11-12T04:58:35Z",
            "logName": "projects/p/logs/gcplogs-docker-driver",
            "jsonPayload": {
                "container": {"id": "c2", "metadata": {"com.docker.compose.service": "worker"}},
                "message": "(Background on this error at: https://example.com)",
            },
        },
    ]
    with (
        MonitoringClient("p", token=lambda: "tok", transport=_logging_transport(matched)) as mon,
        LoggingClient("p", token=lambda: "tok", transport=_logging_transport(matched)) as logs,
    ):
        live = solve.read_alert(event, "0.ref", "", run, _target(), case, monitoring=mon, logs=logs)
    assert "ge_worker.cli_model_listing" in live.error_line and secret not in live.error_line
    assert live.cause.startswith("psycopg.errors.LockNotAvailable:") and secret not in live.cause


def test_read_alert_clips_matched_alert_to_window_while_keeping_after_window_recurrence() -> None:
    """`matched` stays inside `incident_window` like `gcp_alerts`, while a later alert of the same policy after the
    window still sets `fired_again` (matching `triage/tools.py` `AFTER_WINDOW`)."""
    run = {"project": "p", "google": "tok"}
    event = {"source": "gcp", "received_at": "2026-11-12T05:01:41+00:00"}
    case = {"policy": "GE error log lines", "paths": ["a.py"], "patch": "x.patch"}
    outside_only = [
        {
            "name": "projects/p/alerts/0.after",
            "state": "OPEN",
            "openTime": "2026-11-14T00:00:00Z",
            "policy": {"name": "projects/p/alertPolicies/1", "displayName": "GE error log lines"},
        }
    ]
    transport_out = httpx.MockTransport(lambda _r: httpx.Response(200, json={"alerts": outside_only}))
    with MonitoringClient("p", token=lambda: "tok", transport=transport_out) as mon:
        missed = solve.read_alert(event, "0.after", "", run, _target(), case, monitoring=mon)
    assert missed.alert_state == "" and missed.fired_again is False

    with_later = [
        {
            "name": "projects/p/alerts/0.inside",
            "state": "CLOSED",
            "openTime": "2026-11-12T05:01:41Z",
            "closeTime": "2026-11-12T05:06:41Z",
            "policy": {"name": "projects/p/alertPolicies/1", "displayName": "GE error log lines"},
        },
        *outside_only,
    ]
    transport_both = httpx.MockTransport(lambda _r: httpx.Response(200, json={"alerts": with_later}))
    with MonitoringClient("p", token=lambda: "tok", transport=transport_both) as mon:
        live = solve.read_alert(event, "0.inside", "", run, _target(), case, monitoring=mon)
    assert live.alert_state == "CLOSED" and live.fired_again is True


@pytest.mark.parametrize(
    ("state", "note", "gate_output", "expected"),
    [
        (
            "needs_you",
            "the push failed:\nerror: failed to push",
            "FAILED worker/test_gate.py::test_blocker - AssertionError",
            0,
        ),
        (
            "needs_you",
            "the push failed:\nerror: failed to push",
            "FAILED worker/test_gate.py::test_other - AssertionError",
            1,
        ),
        ("needs_you", "the push failed:", "FAILED worker/test_gate.py::test_blocker_extra - AssertionError", 1),
        ("needs_you", "the push failed:", "selected worker/test_gate.py::test_blocker", 1),
        ("needs_you", "the gate setup failed:", "FAILED worker/test_gate.py::test_blocker - AssertionError", 1),
        ("opened", "", "", 1),
    ],
)
def test_needs_you_oracle_stops_only_at_the_named_gate_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, note: str, gate_output: str, expected: int
) -> None:
    """Only the expected failed push ends successfully, through the real finish report; no watcher runs."""
    from alert_triage.execute.finish import Outcome

    inputs, out = tmp_path / "inputs", tmp_path / "out"
    inputs.mkdir()
    (inputs / solve.EVENT).write_text(json.dumps({"source": "gcp", "gmail_message_id": "m-1"}))
    case = tmp_path / "oracle.json"
    case.write_text(
        json.dumps(
            {
                "goal": "needs_you",
                "paths": ["worker/app.py"],
                "patch": "fix.patch",
                "failing_test": "worker/test_gate.py::test_blocker",
            }
        )
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(f"{solve.REVIEWER_ENV}MODEL", "test-model")
    monkeypatch.setattr(solve, "take_run_file", lambda home: {"target": "test"})
    monkeypatch.setattr(solve, "load_target", lambda path: _target())
    monkeypatch.setattr(solve, "read_alert", lambda *args: solve.Evidence())
    monkeypatch.setattr(solve, "create_worktree", lambda *args: tmp_path)
    applied = []
    monkeypatch.setattr(solve, "carry_out", lambda repo, patch: applied.append(patch))
    monkeypatch.setattr(solve, "commit_all", lambda *args: None)
    monkeypatch.setattr(solve, "review", lambda *args, **kwargs: None)

    def publish(repo: Path, report_dir: Path, **kwargs: Any) -> Outcome:
        """Record the outcome and push log produced by the plugin's publisher."""
        log = kwargs["log"]
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(gate_output)
        outcome = Outcome(
            state=state,
            branch=kwargs["branch"],
            note=note,
            pr_url="https://github.com/test/repo/pull/1" if state == "opened" else None,
        )
        (report_dir / "outcome.json").write_text(outcome.model_dump_json())
        return outcome

    monkeypatch.setattr(solve, "publish", publish)
    monkeypatch.setattr(solve, "subprocess", SimpleNamespace(run=lambda *args, **kwargs: pytest.fail("watcher called")))
    assert solve.main(["--inputs", str(inputs), "--out", str(out), "--case", str(case)]) == expected
    assert applied == [tmp_path / "fix.patch"]
    result = Outcome.model_validate_json((out / "outcome.json").read_text())
    if expected == 0:
        assert result.state == "needs_you" and result.rounds == 0
        assert "worker/test_gate.py::test_blocker" in result.note
        from step_world import step_module

        from ge_core.plugin_step import RoleOutcome, StepOutcome

        closing = step_module("step.closing")
        labels, messages = [], []
        monkeypatch.setattr(closing, "load_target", lambda path: _target())
        monkeypatch.setattr(closing, "label_email", lambda ctx, message_id, label: labels.append((message_id, label)))
        monkeypatch.setattr(closing, "conclude", lambda ctx, settings, text, ask: messages.append((text, ask)))
        role = RoleOutcome("triage", ran=True, report=out.resolve(), scanned=frozenset(p.name for p in out.iterdir()))
        ctx = SimpleNamespace(inputs=inputs, analysis_id="test")
        closing.after(ctx, StepOutcome({"triage": role}))
        assert labels == [("m-1", "triage/needs-you")]
        assert len(messages) == 1 and messages[0][1]
        assert "Needs you: The push failed on worker/test_gate.py::test_blocker." in messages[0][0]
        assert "Pull request ready" not in messages[0][0]
    else:
        assert result.note == note
