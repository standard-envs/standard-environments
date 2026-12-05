"""World builds for `fired_again` cases: real later recordings, closed-alert proof, and refusals."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from alert_triage.monitoring import MonitoringClient
from alert_triage.triage import proof
from alert_triage.triage.decision import TriageDecision
from alert_triage.triage.tools import incident_window, read_tools
from at_support import DATA, PLUGIN, REPO_ROOT, world_module
from step_world import step_module

world_builder = world_module("world")
pytestmark = pytest.mark.usefixtures("no_pin_copy")
Call = world_module("exchange").Call
SETTINGS = step_module("step.settings").load_settings()

CASES = PLUGIN / "evals" / "generator" / "cases"
CASE = CASES / "error-line-right-fix"


def _without_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip git fetches and RSA keygen so Monitoring-only world tests finish well under a second."""
    monkeypatch.setattr(world_builder, "shallow_copy", lambda *_: None)
    monkeypatch.setattr(world_builder, "put_on_top", lambda *_: None)
    monkeypatch.setattr(world_builder, "pinned", lambda *_: {})
    monkeypatch.setattr(world_builder, "_key_pair", lambda: ("test-private-key", "test-public-key"))


def _settle_closed(world: Any, run_dir: Path, ref: str, received_at: datetime, opened_after: str) -> TriageDecision:
    """Run the plugin's `gcp_alerts` tool against `world` and settle an `already_fixed` verdict."""
    reader_account = f"{SETTINGS.reader_account}@{world.project}.iam.gserviceaccount.com"
    token = world.fakes["google_sign_in"].issue(reader_account, ["https://www.googleapis.com/auth/monitoring.read"])

    def handle(request: httpx.Request) -> httpx.Response:
        """Route one HTTP request to `world.router` as the sidecar does."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = world.router.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    with MonitoringClient(world.project, token=lambda: token, transport=httpx.MockTransport(handle)) as monitoring:
        tools = read_tools(
            monitoring=monitoring,
            logs=cast(Any, None),
            error_reports=cast(Any, None),
            iam=cast(Any, None),
            osv=cast(Any, None),
            repo_dir=run_dir,
            run_dir=run_dir,
            record_start=re.compile(r"^"),
            window=incident_window(received_at),
        )
        gcp_alerts = next(tool for tool in tools if tool.name == "gcp_alerts")
        gcp_alerts.invoke({"opened_after": opened_after})
    decision = TriageDecision(
        verdict="already_fixed",
        severity="high",
        level="L0",
        signals=["alert closed"],
        affected=[],
        reason="Alert closed.",
        packages=[],
    )
    (run_dir / "decision.json").write_text(decision.model_dump_json())
    settled = asyncio.run(proof.settle(decision, run_dir, [], "o/r", ref, "alert"))
    assert settled is not None
    return settled


def test_a_fired_again_world_lays_the_next_recorded_alert_so_closed_proof_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`0.oel2nxxyez9c` is the last `GE error log lines` alert in `alerts-2026-11-02_03.json`: `fired_again` lays
    the next recorded firing from `alerts.json` verbatim so `proof.settle` refuses `already_fixed`."""
    _without_git(monkeypatch)
    base = (CASE / "case.toml").read_text()
    base = base.replace('ref = "0.oex726qkyyoz"', 'ref = "0.oel2nxxyez9c"')
    base = base.replace(
        'alerts = "tests/data/monitoring/alerts-2026-11-12.json"',
        'alerts = "tests/data/monitoring/alerts-2026-11-02_03.json"',
    )
    received = datetime(2026, 11, 3, 14, 15, tzinfo=UTC)

    fired_case = tmp_path / "fired-case"
    fired_case.mkdir()
    (fired_case / "case.toml").write_text(base)
    fired_world = world_builder.build(fired_case, tmp_path / "fired-world", REPO_ROOT)
    fired_run = tmp_path / "fired-run"
    fired_run.mkdir()
    settled_fired = _settle_closed(fired_world, fired_run, "0.oel2nxxyez9c", received, "2026-11-03T14:00:00Z")

    quiet_case = tmp_path / "quiet-case"
    quiet_case.mkdir()
    (quiet_case / "case.toml").write_text(base.replace("fired_again = true", "fired_again = false"))
    quiet_world = world_builder.build(quiet_case, tmp_path / "quiet-world", REPO_ROOT)
    quiet_run = tmp_path / "quiet-run"
    quiet_run.mkdir()
    settled_quiet = _settle_closed(quiet_world, quiet_run, "0.oel2nxxyez9c", received, "2026-11-03T14:00:00Z")

    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    expected_next = next(a for a in recorded if a["name"].endswith("/0.oenguc6f4vlw"))
    reader_account = f"{SETTINGS.reader_account}@{fired_world.project}.iam.gserviceaccount.com"
    token = fired_world.fakes["google_sign_in"].issue(
        reader_account, ["https://www.googleapis.com/auth/monitoring.read"]
    )
    listed = fired_world.router.answer(
        Call(
            "GET",
            "monitoring.googleapis.com",
            f"/v3/projects/{fired_world.project}/alerts",
            {"authorization": f"Bearer {token}"},
            b"",
            "filter=open_time+%3E%3D+%222026-11-05T00%3A00%3A00Z%22",
        )
    )

    assert settled_fired.verdict == "real"
    assert settled_quiet.verdict == "already_fixed"
    assert listed.status == 200 and listed.body["alerts"] == [expected_next]
    assert expected_next["name"] not in quiet_world.fakes["monitoring"].state()["alerts"]


def test_a_fired_again_world_lays_an_in_window_recorded_alert_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a `fired_again` case's own alert file holds only `0.oenv1l4xpgcg`, `world.build` lays the next
    in-window recording (`0.oeo12ydif2ku`) verbatim from `alerts.json`, so `gcp_alerts` writes both and proof fails."""
    _without_git(monkeypatch)
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    case_alert = next(a for a in recorded if a["name"].endswith("/0.oenv1l4xpgcg"))
    expected_next = next(a for a in recorded if a["name"].endswith("/0.oeo12ydif2ku"))
    orig_recorded = world_builder._recorded
    single_path = "tests/data/monitoring/alerts-before-1015.json"

    def patched_recorded(path: str) -> Any:
        """Serve only the case alert for `single_path` while keeping the real recordings intact."""
        return {"alerts": [case_alert]} if path == single_path else orig_recorded(path)

    monkeypatch.setattr(world_builder, "_recorded", patched_recorded)
    text = (
        (CASE / "case.toml")
        .read_text()
        .replace('ref = "0.oex726qkyyoz"', 'ref = "0.oenv1l4xpgcg"')
        .replace('alerts = "tests/data/monitoring/alerts-2026-11-12.json"', f'alerts = "{single_path}"')
    )
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "case.toml").write_text(text)
    world = world_builder.build(case_dir, tmp_path / "world", REPO_ROOT)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    received = datetime(2026, 11, 5, 14, 45, tzinfo=UTC)
    settled = _settle_closed(world, run_dir, "0.oenv1l4xpgcg", received, "2026-11-05T14:00:00Z")

    evidence = json.loads((run_dir / "evidence" / "gcp-alerts.json").read_text())
    reader_account = f"{SETTINGS.reader_account}@{world.project}.iam.gserviceaccount.com"
    token = world.fakes["google_sign_in"].issue(reader_account, ["https://www.googleapis.com/auth/monitoring.read"])
    listed = world.router.answer(
        Call(
            "GET",
            "monitoring.googleapis.com",
            f"/v3/projects/{world.project}/alerts",
            {"authorization": f"Bearer {token}"},
            b"",
        )
    )

    assert settled.verdict == "real"
    assert set(evidence) == {case_alert["name"], expected_next["name"]}
    assert listed.status == 200 and listed.body["alerts"] == [expected_next, case_alert]


@pytest.mark.parametrize(
    ("edits", "refusal"),
    [
        ([('ref = "0.oex726qkyyoz"', 'ref = "0.oex78vy3zo5h"')], "no recorded alert of policy 'GE error log lines'"),
        (
            [
                ('ref = "0.oex726qkyyoz"', 'ref = "0.oekktttm254s"'),
                ('policy = "GE error log lines"', 'policy = "GE API not ready"'),
                (
                    'alerts = "tests/data/monitoring/alerts-2026-11-12.json"',
                    'alerts = "tests/data/monitoring/alerts-2026-11-02_03.json"',
                ),
            ],
            "no recorded alert of policy 'GE API not ready'",
        ),
        (
            [
                ('ref = "0.oex726qkyyoz"', 'ref = "0.oeo14a80eebk"'),
                (
                    'alerts = "tests/data/monitoring/alerts-2026-11-12.json"',
                    'alerts = "tests/data/monitoring/alerts.json"',
                ),
            ],
            "has policy 'GE failed jobs', not 'GE error log lines'",
        ),
    ],
    ids=["no-later-for-error-lines", "single-recorded-policy", "case-alert-policy-mismatch"],
)
def test_a_fired_again_case_with_no_later_recorded_alert_is_refused_naming_its_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edits: list[tuple[str, str]], refusal: str
) -> None:
    """When no real later firing exists for the policy, `world.build` refuses before making a key."""
    monkeypatch.setattr(world_builder, "_key_pair", lambda: pytest.fail("a key was made for a refused case"))
    text = (CASE / "case.toml").read_text()
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "case.toml").write_text(text)
    folder = tmp_path / "world"
    folder.mkdir()

    with pytest.raises(ValueError, match=refusal):
        world_builder.build(case_dir, folder, REPO_ROOT)
    assert list(folder.iterdir()) == []


def test_inputs_includes_recorded_alerts_for_fired_again_cases_only() -> None:
    """A `fired_again` case ships qualifying recorded alert pages to the sidecar; other cases do not."""
    recorded = {PLUGIN / path for path in world_builder._recorded_alert_files()}
    required = {
        DATA / "monitoring" / "alerts-2026-11-02_03.json",
        DATA / "monitoring" / "alerts.json",
        DATA / "monitoring" / "alerts-2026-11-12.json",
    }
    excluded = {DATA / "monitoring" / "alerts-before-1015.json", DATA / "monitoring" / "alerts-wal.json"}
    assert required <= recorded
    assert excluded.isdisjoint(recorded)
    fired_inputs = world_builder.inputs(CASE)
    assert len(fired_inputs) == len(set(fired_inputs))
    assert recorded <= set(fired_inputs)
    assert recorded.isdisjoint(world_builder.inputs(CASES / "dependency-bump"))


def test_a_new_recorded_alert_page_is_discovered_without_a_code_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any `alerts*.json` mapping with an `alerts` list feeds `fired_again`; non-mapping JSON is skipped."""
    folder = tmp_path / "tests" / "data" / "monitoring"
    folder.mkdir(parents=True)
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    latest = next(a for a in recorded if a["name"].endswith("/0.oeo12ydif2ku"))
    newer = {
        **latest,
        "name": latest["name"].replace("0.oeo12ydif2ku", "0.oeo999999999"),
        "openTime": "2026-11-06T00:00:00Z",
    }
    (folder / "alerts-2026-11-06.json").write_text(json.dumps({"alerts": [newer]}))
    (folder / "alerts-empty.json").write_text("{}")
    (folder / "alerts-list.json").write_text("[]")
    (folder / "alerts-null.json").write_text("null")
    monkeypatch.setattr(world_builder, "PLUGIN", tmp_path)

    assert world_builder._recorded_alert_files() == ("tests/data/monitoring/alerts-2026-11-06.json",)
    out = world_builder._with_later_alert(
        [latest],
        {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
        "general-envs-poc-20260824",
        CASE,
    )
    assert out == [latest, newer]


def test_recurrence_selection_excludes_alerts_from_other_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign-project candidate opening earlier is skipped, and no same-project candidate raises `ValueError`."""
    folder = tmp_path / "tests" / "data" / "monitoring"
    folder.mkdir(parents=True)
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    latest = next(a for a in recorded if a["name"].endswith("/0.oeo12ydif2ku"))
    foreign = {
        **latest,
        "name": "projects/other-project/alerts/0.oeo999999991",
        "openTime": "2026-11-05T20:00:00Z",
    }
    local = {
        **latest,
        "name": latest["name"].replace("0.oeo12ydif2ku", "0.oeo999999992"),
        "openTime": "2026-11-05T21:00:00Z",
    }
    monkeypatch.setattr(world_builder, "PLUGIN", tmp_path)
    (folder / "alerts-foreign.json").write_text(json.dumps({"alerts": [foreign]}))

    with pytest.raises(ValueError, match="no recorded alert of policy 'GE error log lines'"):
        world_builder._with_later_alert(
            [latest],
            {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
            "general-envs-poc-20260824",
            CASE,
        )

    (folder / "alerts-local.json").write_text(json.dumps({"alerts": [local]}))
    out = world_builder._with_later_alert(
        [latest],
        {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
        "general-envs-poc-20260824",
        CASE,
    )
    assert out == [latest, local]


def test_a_fired_again_case_whose_own_alert_is_absent_lays_nothing() -> None:
    """When the case's own alert is not in `alerts`, `_alert_has_closed` already fails so nothing is added."""
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    single = [next(a for a in recorded if a["name"].endswith("/0.oenv1l4xpgcg"))]
    out = world_builder._with_later_alert(
        single,
        {"ref": "0.oex726qkyyoz", "policy": "GE error log lines", "fired_again": True},
        "general-envs-poc-20260824",
        CASE,
    )
    assert out == single


def test_malformed_recorded_alerts_raise_value_error_instead_of_key_or_attribute_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing `name`/`openTime`, malformed `name`, or `policy: null` fails with `ValueError`, not Key/Index/Attr."""
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    sample = next(a for a in recorded if a["name"].endswith("/0.oeo12ydif2ku"))
    no_time = {k: v for k, v in sample.items() if k != "openTime"}
    null_policy = {**sample, "policy": None}
    no_name = {k: v for k, v in sample.items() if k != "name"}
    bad_name = {**sample, "name": "bare-id"}

    with pytest.raises(ValueError, match="has no openTime"):
        world_builder._with_later_alert(
            [no_time],
            {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
            "general-envs-poc-20260824",
            CASE,
        )
    with pytest.raises(ValueError, match="has policy None, not 'GE error log lines'"):
        world_builder._with_later_alert(
            [null_policy],
            {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
            "general-envs-poc-20260824",
            CASE,
        )
    for bad in (no_name, bad_name):
        folder = tmp_path / f"bad-{bad.get('name', 'none')}"
        mon = folder / "tests" / "data" / "monitoring"
        mon.mkdir(parents=True)
        (mon / "alerts-bad.json").write_text(json.dumps({"alerts": [bad]}))
        monkeypatch.setattr(world_builder, "PLUGIN", folder)
        with pytest.raises(ValueError, match="malformed name"):
            world_builder._with_later_alert(
                [sample],
                {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
                "general-envs-poc-20260824",
                CASE,
            )
