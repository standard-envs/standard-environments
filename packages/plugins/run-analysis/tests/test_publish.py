"""ra_publish against the stub platform: what it packs, where it posts, what it refuses."""

from __future__ import annotations

import io
import json
import os
import tarfile

import pytest
import ra_fetch
import ra_publish
from ra_common import Fatal
from ra_test_support import EARLY, LATE, request_key
from test_fetch import ROUND, round_world


def test_a_round_report_posts_only_the_report_against_its_revision(api, out, capsys):
    """2026-10-08: the pack holds the summary, CSV, ledger, index and sections, never raw/,
    and the request names the round and the revision run.json recorded."""
    round_world(api)
    assert ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    (out / "SUMMARY.md").write_text("# Run analysis: master summary\n")
    (out / "results.csv").write_text("task_id,outcome\n")
    (out / "ledger.tsv").write_text("task_id\tstate\n")
    (out / "metrics.json").write_text('{"schema": 1, "executions": []}\n')
    (out / "findings.json").write_text('{"schema": 1, "misses": []}\n')
    (out / "recommendations.json").write_text('{"schema": 1, "suggestions": [], "verdicts": []}\n')
    (out / "sections" / "tool_api_use").mkdir(parents=True)
    (out / "sections" / "tool_api_use" / "summary.md").write_text("# Tool & API Use\n")
    (out / "sections" / "tool_api_use" / "draft-analysis.md").write_text("unfinished\n")
    params = {
        "producer": f"run-analysis@{ra_publish.version()}",
        "revision": "1",
        "model": "claude-sonnet-5-5",
    }
    api.world[request_key(f"/rounds/{ROUND}/analyses", params)] = {
        "analysis_id": "8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10",
        "round_id": ROUND,
        "file_count": 4,
    }

    code = ra_publish.main(["--out", str(out), "--model", "claude-sonnet-5-5", "--json"])
    printed = json.loads(capsys.readouterr().out)

    assert code == 0
    assert printed["url"] == "/benchmarks/analyses/8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10"
    method, key, auth = api.requests[-1]
    assert (method, auth) == ("POST", "Bearer ge-sk-test-user")
    assert key == request_key(f"/rounds/{ROUND}/analyses", params)
    with tarfile.open(fileobj=io.BytesIO(api.bodies[-1]), mode="r:gz") as archive:
        names = sorted(archive.getnames())
    assert names == [
        "SUMMARY.md",
        "ledger.tsv",
        "findings.json",
        "metrics.json",
        "recommendations.json",
        "results.csv",
        "run.json",
        "sections/tool_api_use/summary.md",
    ]


def _report(out) -> None:
    """The report files ra_report.py finish leaves, beside the run.json ra_fetch wrote."""
    (out / "SUMMARY.md").write_text("# Run analysis: master summary\n")
    (out / "results.csv").write_text("task_id,outcome\n")
    (out / "ledger.tsv").write_text("task_id\tstate\n")
    (out / "metrics.json").write_text('{"schema": 1, "executions": []}\n')
    (out / "findings.json").write_text('{"schema": 1, "misses": []}\n')
    (out / "recommendations.json").write_text('{"schema": 1, "suggestions": [], "verdicts": []}\n')


def test_one_run_group_report_posts_against_that_group(api, out, capsys):
    """ge-analyze (2026-10-10): a run group, a custom benchmark's included, has a place to
    publish to, so a folder fetched with one --group posts to /analyses?group_id=."""
    assert ra_fetch.main(["--group", EARLY, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    _report(out)
    params = [("group_id", EARLY), ("producer", f"run-analysis@{ra_publish.version()}")]
    api.world[request_key("/analyses", params)] = {
        "analysis_id": "1f0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10",
        "target_kind": "run_group",
        "file_count": 4,
    }

    code = ra_publish.main(["--out", str(out), "--json"])

    assert code == 0, capsys.readouterr().err
    assert json.loads(capsys.readouterr().out)["target"] == "run_group"
    assert api.requests[-1][:2] == ("POST", request_key("/analyses", params))


def test_a_jobs_report_posts_against_every_job_it_read(api, out, capsys):
    """ge-analyze (2026-10-10): a My-tasks selection publishes once, naming each job."""
    first, second = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2", "5bef910c-d54e-4c0f-90ff-376a59d11110"
    assert ra_fetch.main(["--job", first, "--job", second, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    _report(out)
    params = [("job_id", first), ("job_id", second), ("producer", f"run-analysis@{ra_publish.version()}")]
    api.world[request_key("/analyses", params)] = {
        "analysis_id": "2f0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10",
        "target_kind": "jobs",
        "file_count": 4,
    }

    code = ra_publish.main(["--out", str(out), "--json"])

    assert code == 0, capsys.readouterr().err
    assert api.requests[-1][:2] == ("POST", request_key("/analyses", params))


def test_a_report_over_several_run_groups_is_not_published(api, out, capsys):
    """Several run groups have no one target, so the report stays on this machine."""
    assert ra_fetch.main(["--group", EARLY, "--group", LATE, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    _report(out)

    code = ra_publish.main(["--out", str(out), "--json"])

    assert code == 2
    assert "one --group" in capsys.readouterr().err
    assert all(method == "GET" for method, _, _ in api.requests)


def _required(out) -> None:
    """The report files every published folder holds, written as plain files."""
    for name in ra_publish.REPORT_FILES:
        (out / name).write_text("x\n")


def test_a_report_missing_a_required_file_is_not_published(api, out, capsys):
    """Review (CodeRabbit, PR 222): a folder without its ledger was published anyway, so a
    report missing any of SUMMARY.md, results.csv, ledger.tsv or run.json is refused."""
    round_world(api)
    assert ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    (out / "SUMMARY.md").write_text("# Run analysis: master summary\n")
    (out / "results.csv").write_text("task_id,outcome\n")

    code = ra_publish.main(["--out", str(out), "--json"])

    assert code == 2
    assert "ledger.tsv" in capsys.readouterr().err
    assert all(method == "GET" for method, _, _ in api.requests)


def test_a_symlink_in_the_report_is_never_packed(tmp_path):
    """Security review (2026-10-08): a link in the report folder may point anywhere on this
    machine, so the pack holds regular files only and no link or its target path."""
    out = tmp_path / "out"
    (out / "sections" / "g").mkdir(parents=True)
    (tmp_path / "private.txt").write_text("secret\n")
    _required(out)
    (out / "sections" / "g" / "summary.md").symlink_to(tmp_path / "private.txt")
    (out / "sections" / "g" / "analysis.md").write_text("# Analysis\n")

    with tarfile.open(ra_publish.pack(out), mode="r:gz") as archive:
        members = archive.getmembers()
    (out / "results.csv").unlink()
    (out / "results.csv").symlink_to(tmp_path / "private.txt")

    assert sorted(m.name for m in members) == [
        *sorted(ra_publish.REPORT_FILES),
        "sections/g/analysis.md",
    ]
    with pytest.raises(Fatal, match="results.csv"):
        ra_publish.pack(out)
    assert all(m.isfile() for m in members)


def test_a_linked_directory_or_hard_link_in_the_report_is_never_packed(tmp_path):
    """Security review (2026-10-08): files reached through a linked directory, and hard
    links to files elsewhere, are left out; only files written inside the folder go."""
    out = tmp_path / "out"
    (out / "sections" / "g").mkdir(parents=True)
    private = tmp_path / "private"
    (private / "deep").mkdir(parents=True)
    (private / "deep" / "key.md").write_text("secret\n")
    (tmp_path / "token.md").write_text("secret\n")
    _required(out)
    (out / "sections" / "linked").symlink_to(private, target_is_directory=True)
    os.link(tmp_path / "token.md", out / "sections" / "g" / "summary.md")
    (out / "sections" / "g" / "analysis.md").write_text("# Analysis\n")

    with tarfile.open(ra_publish.pack(out), mode="r:gz") as archive:
        names = sorted(archive.getnames())

    assert names == [*sorted(ra_publish.REPORT_FILES), "sections/g/analysis.md"]


def test_a_publish_names_no_launch_and_leaves_no_receipt(api, out, capsys, monkeypatch):
    """In-app runs never publish (the app files the report), so a stray RUN_ANALYSIS_LAUNCH
    is not sent and nothing is written for a grader to read."""
    first = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2"
    assert ra_fetch.main(["--job", first, "--out", str(out), "--json"]) == 0
    capsys.readouterr()
    _report(out)
    monkeypatch.setenv("RUN_ANALYSIS_LAUNCH", "5f0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10")
    params = [("job_id", first), ("producer", f"run-analysis@{ra_publish.version()}")]
    api.world[request_key("/analyses", params)] = {"analysis_id": first, "target_kind": "jobs", "file_count": 4}

    code = ra_publish.main(["--out", str(out), "--json"])

    assert code == 0, capsys.readouterr().err
    assert api.requests[-1][:2] == ("POST", request_key("/analyses", params))
    assert not (out / "published.json").exists()


def test_a_key_in_the_environment_alone_is_refused(api, out, capsys, monkeypatch):
    """The key comes from the file RUN_ANALYSIS_API_KEY_FILE names; no run hands the
    plugin a key in its environment."""
    monkeypatch.delenv("RUN_ANALYSIS_API_KEY_FILE")
    monkeypatch.setenv("RUN_ANALYSIS_API_KEY", "ge-sk-test-user")

    with pytest.raises(Fatal, match="RUN_ANALYSIS_API_KEY_FILE"):
        ra_fetch.credentials()


def test_the_plugin_ships_no_skill_folder_packer():
    """The app publishes the skill folder from plugin.toml (ge_core.run_plugins), so no
    script packs one for upload."""
    import ra_common

    assert not (ra_common.PLUGIN_ROOT / "scripts" / "ra_skill_folder.py").exists()
