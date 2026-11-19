"""ra_fetch against recorded platform responses: the index it writes and the files it downloads."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import ra_fetch
from ra_test_support import (
    DATASET,
    EARLY,
    LATE,
    RERUN,
    TASK_FAILED_THEN_PASSED,
    TASK_NEVER_PASSED,
    TASK_PASSED_ONCE,
    TRIAL_PASSED_ONCE,
    WORLD,
    request_key,
    summary_of,
)

ARCHIVE_SUFFIXES = (".tar", ".gz", ".tgz", ".zip", ".bz2", ".xz", ".zst", ".7z", ".rar")
TRIAL_RERUN_PASS = "07ff9f21-0fcb-46ed-879d-565759abb212"


def fetch(out, capsys, *groups, extra=()):
    """Run ra_fetch on run groups and return (exit code, printed JSON, index)."""
    argv = [arg for group in groups for arg in ("--group", group)]
    code = ra_fetch.main([*argv, "--out", str(out), "--json", *extra])
    printed = capsys.readouterr()
    index = json.loads((out / "run.json").read_text()) if (out / "run.json").exists() else None
    return code, (json.loads(printed.out) if printed.out.strip() else printed.err), index


def listed(route, name):
    """One recorded listing row, by the end of its path."""
    return next(row for row in WORLD[route]["files"] if row["path"] == name or row["path"].endswith("/" + name))


def execution(index, job_prefix):
    """The one execution whose job id starts with a prefix."""
    (found,) = [e for e in index["executions"] if e["job_id"].startswith(job_prefix)]
    return found


def test_two_run_groups_index_every_execution_that_ran_and_download_each_trial(api, out, capsys):
    """Two run groups index every execution that ran and download each trial."""
    code, summary, index = fetch(out, capsys, EARLY, RERUN)
    assert code == 0
    assert len(index["executions"]) == summary["executions"] == 7
    trial_dirs = [out / e["files"]["dir"] for e in index["executions"] if e["trial_id"]]
    assert len(trial_dirs) == 5 and all(d.is_dir() for d in trial_dirs)
    passed = execution(index, "36b2c522")
    assert json.loads((out / passed["files"]["dir"] / "result.json").read_text())["n_total_trials"] == 1
    assert [g["group_id"] for g in index["run_groups"]] == [EARLY, RERUN]
    assert not [p for p in (out / "raw").rglob("*") if p.name.endswith(ARCHIVE_SUFFIXES)]


def test_second_run_downloads_nothing(api, out, capsys):
    """Second run downloads nothing."""
    fetch(out, capsys, EARLY, RERUN)
    before = len(api.downloads())
    code, summary, _ = fetch(out, capsys, EARLY, RERUN)
    assert code == 0 and summary["downloaded_files"] == 0
    assert len(api.downloads()) == before


def test_a_later_run_adds_its_run_group_to_the_same_folder(api, out, capsys):
    """A later run adds its run group to the same folder."""
    fetch(out, capsys, EARLY)
    _, _, index = fetch(out, capsys, RERUN)
    assert [g["group_id"] for g in index["run_groups"]] == [EARLY, RERUN]
    assert len(index["executions"]) == 7


def test_short_id_resolves_through_the_benchmark(api, out, capsys):
    """Short id resolves through the benchmark."""
    code, _, index = fetch(out, capsys, "bca33fc1", extra=["--benchmark", DATASET])
    assert code == 0 and index["run_groups"][0]["group_id"] == EARLY


def test_short_id_matching_two_run_groups_names_both(api, out, capsys):
    """Short id matching two run groups names both."""
    code, error, _ = fetch(out, capsys, "d", extra=["--benchmark", DATASET])
    assert code == 2 and "d9157dab" in error and "d4d89745" in error


def test_short_id_matching_nothing_names_the_benchmark(api, out, capsys):
    """Short id matching nothing names the benchmark."""
    code, error, _ = fetch(out, capsys, "ffffffff", extra=["--benchmark", DATASET])
    assert code == 2 and DATASET in error


def test_run_groups_of_two_benchmarks_are_refused_before_any_download(api, out, capsys):
    """Run groups of two benchmarks are refused before any download."""
    api.world[f"/run-groups/{RERUN}"]["dataset_id"] = "00000000-0000-0000-0000-000000000000"
    code, error, _ = fetch(out, capsys, EARLY, RERUN)
    assert code == 2 and "one benchmark" in error
    assert api.downloads() == []


def test_failed_job_without_a_trial_is_a_failed_execution_carrying_the_job_reason(api, out, capsys):
    """Failed job without a trial is a failed execution carrying the job reason."""
    _, _, index = fetch(out, capsys, EARLY)
    no_trial = execution(index, "31b273d6")
    assert no_trial["task_id"] == TASK_FAILED_THEN_PASSED
    assert (no_trial["outcome"], no_trial["trial_id"], no_trial["reward"], no_trial["passed"]) == (
        "failed",
        None,
        None,
        False,
    )
    assert "environment_image_unavailable" in no_trial["platform_signal"]
    assert no_trial["error_excerpt"].startswith("pinchbench-grader:0.1.0: tagging")


def test_cancelled_job_without_a_trial_is_ignored(api, out, capsys):
    """Cancelled job without a trial is ignored."""
    _, _, index = fetch(out, capsys, EARLY, RERUN, LATE)
    assert len(index["executions"]) == 8
    assert not [e for e in index["executions"] if e["job_id"].startswith("eb9b5c4f")]
    assert TASK_NEVER_PASSED in index["tasks"]


@pytest.mark.parametrize(
    "change, outcome",
    [
        ({"exception_type": "RewardFileNotFoundError", "reward": None, "rewards": []}, "failed"),
        ({"attempt_outcome": "failed"}, "failed"),
        (
            {
                "reward": None,
                "rewards": [
                    {
                        "dimension": "reward",
                        "value": None,
                        "status": "errored",
                        "error": "judge",
                        "attempts": None,
                        "kind": None,
                    }
                ],
            },
            "failed",
        ),
        ({"reward": None, "rewards": []}, "ungraded"),
        (
            {
                "reward": 0.0,
                "score_reason": "no_answer",
                "rewards": [
                    {
                        "dimension": "reward",
                        "value": 0.0,
                        "status": "scored",
                        "error": None,
                        "attempts": None,
                        "kind": None,
                    }
                ],
            },
            "scored",
        ),
    ],
)
def test_outcome_follows_the_trial_fields(api, out, capsys, change, outcome):
    """Outcome follows the trial fields."""
    api.world[f"/trials/{TRIAL_RERUN_PASS}"].update(change)
    _, _, index = fetch(out, capsys, RERUN)
    rerun = execution(index, "9485df73")
    assert rerun["outcome"] == outcome and rerun["passed"] is False
    if "score_reason" in change:
        assert "no_answer" in rerun["platform_signal"]


def test_any_reward_above_zero_passes_unless_the_caller_raises_the_bar(api, out, capsys):
    """Any reward above zero passes unless the caller raises the bar."""
    _, _, index = fetch(out, capsys, RERUN)
    assert (execution(index, "9485df73")["reward"], execution(index, "9485df73")["passed"]) == (0.78, True)
    assert index["pass_bar"] is None
    _, _, index = fetch(out, capsys, RERUN, extra=["--pass-at", "1.0"])
    assert execution(index, "9485df73")["passed"] is False and index["pass_bar"] == 1.0
    _, _, index = fetch(out, capsys, RERUN)
    assert index["pass_bar"] == 1.0, "a rerun without the argument keeps the bar the folder was built with"


def test_archive_rows_are_never_requested_and_are_listed_with_their_size(api, out, capsys):
    """Archive rows are never requested and are listed with their size."""
    row = dict(WORLD[f"/trials/{TRIAL_PASSED_ONCE}/files"]["files"][0])
    api.world[f"/trials/{TRIAL_PASSED_ONCE}/files"]["files"] += [
        {**row, "path": "outputs.tar.gz", "size_bytes": 5_000_000_000, "previewable": False, "downloadable": False},
        {**row, "path": "trial/workspace/data.zip", "size_bytes": 77, "downloadable": True},
        {**row, "path": "trial/core.bin", "size_bytes": 99_000_000, "previewable": False, "downloadable": False},
    ]
    code, _, index = fetch(out, capsys, EARLY)
    files = execution(index, "36b2c522")["files"]
    assert code == 0
    assert {(o["path"], o["size_bytes"], o["reason"]) for o in files["omitted"]} == {
        ("outputs.tar.gz", 5_000_000_000, "archive"),
        ("trial/workspace/data.zip", 77, "archive"),
        ("trial/core.bin", 99_000_000, "not_downloadable"),
    }
    assert not [key for key in api.downloads() if "tar.gz" in key or "data.zip" in key or "core.bin" in key]
    assert not list((out / files["dir"]).rglob("*.gz")) and not list((out / files["dir"]).rglob("*.zip"))


def test_truncated_listing_is_completed_one_directory_at_a_time(api, out, capsys):
    """Truncated listing is completed one directory at a time."""
    route = f"/trials/{TRIAL_PASSED_ONCE}/files"
    result, reward = listed(route, "result.json"), listed(route, "verifier/reward.json")
    trial_dir = reward["path"].split("/")[0]
    api.world[route] = {"files": [result], "truncated": True, "directories": []}
    api.world[request_key(route, {"directory": ""})] = {
        "files": [result],
        "truncated": False,
        "directories": [trial_dir],
    }
    api.world[request_key(route, {"directory": trial_dir})] = {
        "files": [],
        "truncated": False,
        "directories": [f"{trial_dir}/verifier"],
    }
    api.world[request_key(route, {"directory": f"{trial_dir}/verifier"})] = {
        "files": [reward],
        "truncated": False,
        "directories": [],
    }
    code, _, index = fetch(out, capsys, EARLY)
    files = execution(index, "36b2c522")["files"]
    assert code == 0 and files["count"] == 2 and files["complete"] is True
    assert json.loads((out / files["dir"] / reward["path"]).read_text()) == {"reward": 1.0}


def test_a_directory_the_platform_cannot_list_in_full_is_named(api, out, capsys):
    """A directory the platform cannot list in full is named."""
    route = f"/trials/{TRIAL_PASSED_ONCE}/files"
    result = listed(route, "result.json")
    api.world[route] = {"files": [result], "truncated": True, "directories": []}
    api.world[request_key(route, {"directory": ""})] = {"files": [result], "truncated": True, "directories": []}
    _, _, index = fetch(out, capsys, EARLY)
    assert {"path": "/", "size_bytes": None, "reason": "listing_cut"} in execution(index, "36b2c522")["files"][
        "omitted"
    ]


def test_a_path_that_leaves_the_trial_folder_is_refused(api, out, capsys):
    """A path that leaves the trial folder is refused."""
    route = f"/trials/{TRIAL_PASSED_ONCE}/files"
    row = dict(WORLD[route]["files"][0])
    api.world[route]["files"].append({**row, "path": "../../escaped.txt"})
    _, _, index = fetch(out, capsys, EARLY)
    assert ("../../escaped.txt", "unsafe_path") in {
        (o["path"], o["reason"]) for o in execution(index, "36b2c522")["files"]["omitted"]
    }
    assert not (out / "escaped.txt").exists() and not (out.parent / "escaped.txt").exists()


def test_unreadable_run_group_says_not_found_or_not_readable(api, out, capsys):
    """Unreadable run group says not found or not readable."""
    api.world[f"/run-groups/{EARLY}"] = {"__status__": 404}
    code, error, _ = fetch(out, capsys, EARLY)
    assert code == 2 and "not found or is not readable with this key" in error and EARLY in error


def test_dropped_download_leaves_that_execution_incomplete_and_the_next_run_finishes_it(api, out, capsys):
    """Dropped download leaves that execution incomplete and the next run finishes it."""
    dropped = request_key(f"/trials/{TRIAL_PASSED_ONCE}/files/download", {"path": "result.json"})
    api.world[dropped] = {"__drop__": True}
    code, summary, index = fetch(out, capsys, EARLY)
    assert code == 1 and summary["incomplete"] == [execution(index, "36b2c522")["execution_id"]]
    assert execution(index, "36b2c522")["files"]["complete"] is False
    assert not (out / execution(index, "36b2c522")["files"]["dir"] / "result.json").exists()
    api.world[dropped] = WORLD[dropped]
    before = len(api.downloads())
    code, _, index = fetch(out, capsys, EARLY)
    assert code == 0 and execution(index, "36b2c522")["files"]["complete"] is True
    assert {key.split("/")[2] for key in api.downloads()[before:]} == {TRIAL_PASSED_ONCE}


def test_only_get_requests_are_sent_and_each_carries_the_key(api, out, capsys):
    """Only get requests are sent and each carries the key."""
    fetch(out, capsys, EARLY)
    assert {method for method, _, _ in api.requests} == {"GET"}
    assert {auth for _, _, auth in api.requests} == {"Bearer ge-sk-test-user"}
    sent = len(api.requests)
    with pytest.raises(ValueError, match="only reads"):
        ra_fetch.Api.from_env().request("POST", f"/run-groups/{EARLY}/cancel")
    assert len(api.requests) == sent
    assert "ge-sk-test-user" not in (out / "run.json").read_text()


def test_tasks_are_filed_under_their_primary_capability_or_unclassified(api, out, capsys):
    """Tasks are filed under their primary capability or unclassified."""
    api.world[f"/tasks/{TASK_FAILED_THEN_PASSED}"]["capabilities"] = []
    _, _, index = fetch(out, capsys, EARLY)
    assert index["tasks"][TASK_FAILED_THEN_PASSED]["capability_key"] == "unclassified"
    labels = WORLD[f"/tasks/{TASK_PASSED_ONCE}"]["capabilities"]
    assert len(labels) > 1
    assert index["tasks"][TASK_PASSED_ONCE]["capability_label"] == next(c["label"] for c in labels if c["primary"])


def test_single_job_is_indexed_without_run_groups(api, out, capsys):
    """Single job is indexed without run groups."""
    job_id = next(key.split("/")[2] for key in WORLD if key.startswith("/jobs/36b2c522"))
    code = ra_fetch.main(["--job", job_id, "--out", str(out), "--json"])
    index = json.loads((out / "run.json").read_text())
    assert code == 0 and index["mode"] == "job" and index["run_groups"] == []
    (only,) = index["executions"]
    assert (only["task_id"], only["outcome"], only["reward"], only["passed"]) == (TASK_PASSED_ONCE, "scored", 1.0, True)
    assert (out / only["files"]["dir"] / "result.json").is_file()


def test_platform_strings_cannot_steer_where_files_are_written(api, out, capsys):
    """Platform strings cannot steer where files are written."""
    api.world[f"/tasks/{TASK_PASSED_ONCE}"]["capabilities"][0]["key"] = "../../outside"
    api.world[f"/tasks/{TASK_PASSED_ONCE}"]["name"] = "../../../escape"
    _, _, index = fetch(out, capsys, EARLY)
    task = index["tasks"][TASK_PASSED_ONCE]
    assert "/" not in task["capability_key"] and ".." not in task["capability_key"]
    assert "/" not in task["slug"] and not task["slug"].startswith(".")
    assert (out / execution(index, "36b2c522")["files"]["dir"]).resolve().is_relative_to(out.resolve())


def test_an_id_that_is_not_a_uuid_is_refused(api, out, capsys):
    """An id that is not a uuid is refused."""
    job_route = next(key for key in WORLD if key.startswith("/jobs/36b2c522"))
    api.world[job_route]["trial_ids"] = ["../../../../etc"]
    code, error, _ = fetch(out, capsys, EARLY)
    assert code == 2 and "not an id" in error
    assert api.downloads() == []


def test_a_listed_file_the_platform_refuses_to_serve_is_left_out_with_its_size(api, out, capsys):
    """A listed file the platform refuses to serve is left out with its size."""
    route = f"/trials/{TRIAL_PASSED_ONCE}/files"
    row = dict(listed(route, "result.json"))
    api.world[route]["files"].append({**row, "path": "trial/workspace/company_expenses.xlsx", "size_bytes": 4321})
    code, _, index = fetch(out, capsys, EARLY)
    files = execution(index, "36b2c522")["files"]
    assert code == 0 and files["complete"] is True
    assert {
        "path": "trial/workspace/company_expenses.xlsx",
        "size_bytes": 4321,
        "reason": "refused_by_platform",
    } in files["omitted"]


def test_a_key_file_with_more_than_one_line_is_refused_without_printing_the_key(
    api, out, capsys, tmp_path, monkeypatch
):
    """A key file with more than one line is refused without printing the key."""
    key_file = tmp_path / "two-lines.key"
    key_file.write_text("ge-sk-secret-value\nsecond line\n", encoding="utf-8")
    monkeypatch.setenv("RUN_ANALYSIS_API_KEY_FILE", str(key_file))
    code, printed, _ = fetch(out, capsys, EARLY)
    assert code == 2 and "one line" in str(printed) and "ge-sk-secret-value" not in str(printed)


def test_a_lineage_spread_over_two_pages_indexes_every_attempt(api, out, capsys):
    """A lineage spread over two pages indexes every attempt."""
    _, _, one_page = fetch(out / "one", capsys, EARLY)
    whole = api.world[f"/run-groups/{EARLY}/lineage?limit=200"]
    api.world[f"/run-groups/{EARLY}/lineage?limit=200"] = {
        **whole,
        "items": whole["items"][:2],
        "next_cursor": "page-2",
    }
    api.world[request_key(f"/run-groups/{EARLY}/lineage", {"limit": "200", "cursor": "page-2"})] = {
        **whole,
        "items": whole["items"][2:],
        "next_cursor": None,
    }
    code, _, two_pages = fetch(out / "two", capsys, EARLY)
    ids = [{e["execution_id"] for e in index["executions"]} for index in (one_page, two_pages)]
    assert code == 0 and len(whole["items"]) > 2 and ids[0] == ids[1] and ids[0]


@pytest.mark.parametrize("kind", ["dataset_id", "custom_benchmark_id"])
def test_short_id_resolves_from_a_later_page_and_from_a_custom_benchmark(api, out, capsys, kind):
    """Short id resolves from a later page and from a custom benchmark."""
    route = f"/run-groups?dataset_id={DATASET}&limit=100&offset=0"
    groups = api.world[route]["items"]
    later = next(g for g in groups if g["group_id"] == EARLY)
    rest = [g for g in groups if g is not later]
    pages = [
        {"items": rest, "total": len(groups), "limit": 100, "offset": 0},
        {"items": [later], "total": len(groups), "limit": 100, "offset": len(rest)},
    ]
    if kind == "custom_benchmark_id":
        api.world[route] = {"items": [], "total": 0, "limit": 100, "offset": 0}
        for g in groups:
            g["custom_benchmark_id"], g["dataset_id"] = g["dataset_id"], None
    for page in pages:
        api.world[request_key("/run-groups", {kind: DATASET, "limit": "100", "offset": str(page["offset"])})] = page
    code, _, index = fetch(out, capsys, EARLY[:8], extra=["--benchmark", DATASET])
    assert code == 0 and index["run_groups"][0]["group_id"] == EARLY


def test_a_job_argument_that_is_not_a_uuid_is_refused_before_any_request(api, out, capsys):
    """A job argument that is not a uuid is refused before any request."""
    code = ra_fetch.main(["--job", "../run-groups/x", "--out", str(out), "--json"])
    assert code == 2 and "not an id" in capsys.readouterr().err
    assert [key for _, key, _ in api.requests if key.startswith("/jobs")] == []


#: A completed round as `GET /rounds/{id}` answered live on 2026-10-08 (fields and their
#: order recorded then); its two members are trials this recorded world already holds.
ROUND = "6d7db5e0-3754-4812-89b2-0ecae5c16d59"
TRIAL_RERUN_JOB = "9485df73-7b2b-4ad5-b293-815a70814391"


def round_world(api):
    """Add the round to the stub's world and return its route."""
    route = f"/rounds/{ROUND}"
    api.world[route] = {
        "round_id": ROUND,
        "dataset_id": DATASET,
        "config_digest": "sha256:836436ca7c2b2282cbe7a34208cc88cce684f97afb15515a8196ae991287e6d3",
        "round_pool": "community",
        "round_number": 1,
        "revision": 1,
        "membership_digest": "sha256:34b846c85590368a05de82fedc6e4c57d4dae0f59554bc25275ff49e77d27164",
        "completed_at": "2026-10-01T17:41:59.542503Z",
        "incomplete_since": None,
        "registered_at": "2026-10-08T17:10:35.526697Z",
        "members": [
            {
                "trial_id": TRIAL_PASSED_ONCE,
                "task_id": TASK_PASSED_ONCE,
                "job_id": "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2",
                "run_group_id": EARLY,
            },
            {
                "trial_id": TRIAL_RERUN_PASS,
                "task_id": TASK_FAILED_THEN_PASSED,
                "job_id": TRIAL_RERUN_JOB,
                "run_group_id": RERUN,
            },
        ],
    }
    return route


def test_a_round_indexes_one_execution_per_member_and_records_its_revision(api, out, capsys):
    """2026-10-08: `--round` reads the members, not run groups, and keeps the round's revision."""
    round_world(api)

    code = ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"])
    summary = json.loads(capsys.readouterr().out)
    index = json.loads((out / "run.json").read_text())

    assert code == 0 and summary["unreadable"] == 0
    assert index["mode"] == "round" and index["run_groups"] == []
    assert index["round"]["revision"] == 1 and index["round"]["round_id"] == ROUND
    assert index["benchmark"] == {"kind": "dataset", "id": DATASET}
    assert sorted(e["trial_id"] for e in index["executions"]) == sorted([TRIAL_PASSED_ONCE, TRIAL_RERUN_PASS])
    assert {e["run_group_id"] for e in index["executions"]} == {EARLY, RERUN}


def test_a_round_member_whose_files_are_refused_is_marked_unreadable(api, out, capsys):
    """Another contributor's run answers 404 for its files; the fetch finishes and says so."""
    round_world(api)
    api.world[f"/trials/{TRIAL_RERUN_PASS}/files"] = {"__status__": 404}

    code = ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"])
    summary = json.loads(capsys.readouterr().out)
    index = json.loads((out / "run.json").read_text())

    assert code == 0 and summary["unreadable"] == 1 and summary["incomplete"] == []
    refused = next(e for e in index["executions"] if e["trial_id"] == TRIAL_RERUN_PASS)
    assert refused["files"]["unreadable"] is True and refused["files"]["count"] == 0


def test_a_run_group_execution_whose_files_were_purged_is_marked_unreadable(api, out, capsys):
    """Codex (PR 827): a purged run in a group or job set answers 404 for its files; the
    fetch finishes with the other executions and that one judged from its facts."""
    api.world[f"/trials/{TRIAL_PASSED_ONCE}/files"] = {"__status__": 404}

    code = ra_fetch.main(["--group", EARLY, "--out", str(out), "--json"])
    summary = json.loads(capsys.readouterr().out)
    index = json.loads((out / "run.json").read_text())

    assert code == 0 and summary["unreadable"] == 1 and summary["incomplete"] == []
    purged = next(e for e in index["executions"] if e["trial_id"] == TRIAL_PASSED_ONCE)
    assert purged["files"]["unreadable"] is True and purged["files"]["count"] == 0


def test_a_round_member_whose_job_is_not_served_is_left_out_and_named(api, out, capsys):
    """A contributor reads another contributor's round member as 404 (job and trial are
    theirs alone); the round is analyzed from the members it can read, and run.json
    names the rest, since a member's ids alone say nothing of its outcome."""
    round_world(api)
    api.world[f"/jobs/{TRIAL_RERUN_JOB}"] = {"__status__": 404}

    code = ra_fetch.main(["--round", ROUND, "--out", str(out), "--json"])
    index = json.loads((out / "run.json").read_text())

    assert code == 0
    assert index["members_unreadable"] == [TRIAL_RERUN_JOB]
    assert [e["trial_id"] for e in index["executions"]] == [TRIAL_PASSED_ONCE]
    assert set(index["tasks"]) == {TASK_PASSED_ONCE}


def test_several_jobs_are_indexed_as_one_set_of_tasks(api, out, capsys):
    """ge-analyze (2026-10-10): a My-tasks selection names one job per task; each is read,
    a repeat counts once, and run.json keeps the jobs it was given."""
    first, second = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2", "5bef910c-d54e-4c0f-90ff-376a59d11110"

    code = ra_fetch.main(["--job", first, "--job", second, "--job", first, "--out", str(out), "--json"])

    index = json.loads((out / "run.json").read_text())
    assert code == 0 and index["mode"] == "job"
    assert index["job_ids"] == [first, second]
    assert {e["task_id"] for e in index["executions"]} == {TASK_PASSED_ONCE, TASK_NEVER_PASSED}


def test_a_job_with_no_trial_is_left_out_of_a_jobs_target(api, out, capsys):
    """A cancelled job that never ran leaves the selection's other jobs to analyze; run.json
    names it, and a target with nothing that ran at all is still refused."""
    ran, empty = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2", "eb9b5c4f-00d6-43d2-83e7-c607667a60a7"

    code = ra_fetch.main(["--job", ran, "--job", empty, "--out", str(out), "--json"])
    index = json.loads((out / "run.json").read_text())
    alone = ra_fetch.main(["--job", empty, "--out", str(out / "alone"), "--json"])

    assert code == 0 and index["job_ids"] == [ran, empty]
    assert index["jobs_not_run"] == [empty]
    assert {e["job_id"] for e in index["executions"]} == {ran}
    assert alone == 2 and "nothing to analyze" in capsys.readouterr().err


def _recording(world, root):
    """The app's recorded inputs for a world: each read body by path, and each served file
    under files/<trial_id>/<path>, as the platform stages them for an in-app run."""
    import urllib.parse

    responses = {}
    for key, body in world.items():
        path, _, query = key.partition("?")
        if path.endswith("/files/download"):
            trial_id = path.split("/")[2]
            name = urllib.parse.parse_qs(query)["path"][0]
            if isinstance(body, dict) and "__text__" in body:
                target = root / "files" / trial_id / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body["__text__"], encoding="utf-8")
        elif path != "/run-groups":
            responses[key if query == "phase=agent" else path] = body
    (root / "responses.json").write_text(json.dumps(responses), encoding="utf-8")
    return root


def test_recorded_inputs_replay_the_same_index_and_files(api, tmp_path, capsys):
    """In-app, the fetch reads the platform's recorded responses and staged files instead of
    the network, and writes the same run.json and run folder."""
    live = tmp_path / "live"
    assert fetch(live, capsys, EARLY, RERUN)[0] == 0
    recorded = _recording(WORLD, tmp_path / "inputs")
    replay = tmp_path / "replay"

    code, _, index = fetch(replay, capsys, EARLY, RERUN, extra=("--recorded", str(recorded)))

    assert code == 0
    assert index == json.loads((live / "run.json").read_text())

    def files(root):
        """Every run file under a folder's raw/, by relative path."""
        return sorted(p.relative_to(root).as_posix() for p in (root / "raw").rglob("*") if p.is_file())

    assert files(replay) == files(live)


def test_a_replay_holds_each_staged_file_once_and_can_run_again(api, tmp_path, capsys):
    """A Cloud Run job's filesystem is held in memory, so raw/ links each staged file
    instead of copying it; the inputs stay whole for a second replay."""
    import os

    recorded = _recording(WORLD, tmp_path / "inputs")
    staged = {p.stat().st_ino for p in (recorded / "files").rglob("*") if p.is_file()}

    first, _, index = fetch(tmp_path / "replay", capsys, EARLY, RERUN, extra=("--recorded", str(recorded)))
    again, _, rerun = fetch(tmp_path / "again", capsys, EARLY, RERUN, extra=("--recorded", str(recorded)))

    fetched = [p for p in (tmp_path / "replay" / "raw").rglob("*") if p.is_file()]
    assert first == again == 0 and fetched
    assert {os.stat(p).st_ino for p in fetched} <= staged
    assert rerun == index


def test_run_json_names_each_tasks_report_file(api, out, capsys):
    """The app opens a task's report from this field, so the folder layout and slug rule
    stay the plugin's own."""
    _, _, index = fetch(out, capsys, EARLY)
    for task_id, task in index["tasks"].items():
        assert task["report"] == summary_of(index, task_id)
        assert task["report"].startswith(f"sections/{task['capability_key']}/tasks/")


def test_a_renamed_slug_never_collides_with_another_tasks_natural_slug():
    """Two `foo` tasks rename the second to `foo-<id>`; a third task already named that
    must not share its folder, or one analysis would overwrite the other."""
    second = "bbbbbbbb-0000-0000-0000-000000000002"
    names = {
        "aaaaaaaa-0000-0000-0000-000000000001": "foo",
        second: "foo",
        "cccccccc-0000-0000-0000-000000000003": f"foo-{second[:8]}",
    }

    class Tasks:
        """Serves each task's record by id."""

        def json(self, path, **_):
            """The `/tasks/<id>` body; like the platform, NotFound for a tree it does not serve."""
            if path.endswith("/tree"):
                raise ra_fetch.NotFound(path)
            task_id = path.rsplit("/", 1)[-1]
            return {"org": "acme", "name": names[task_id], "capabilities": []}

    tasks = ra_fetch.file_tasks(Tasks(), [], list(names))

    slugs = [task["slug"] for task in tasks.values()]
    assert len(set(slugs)) == len(slugs), slugs


def test_a_job_two_lineage_slots_share_is_read_once_with_each_trial_its_own_model():
    """A run group's job holds every target's trial, and each target's slot names it:
    its trials are indexed once, each under the agent and model that ran it."""
    group, job_id, task_id = (
        "11111111-0000-0000-0000-000000000001",
        "22222222-0000-0000-0000-000000000002",
        "33333333-0000-0000-0000-000000000003",
    )
    trial_a, trial_b = "44444444-0000-0000-0000-000000000004", "55555555-0000-0000-0000-000000000005"
    responses = {
        f"/run-groups/{group}/lineage": {
            "items": [
                {"job_id": job_id, "task_id": task_id, "target_ordinal": 0, "sample_ordinal": 0, "attempt_number": 0},
                {"job_id": job_id, "task_id": task_id, "target_ordinal": 1, "sample_ordinal": 0, "attempt_number": 0},
            ]
        },
        f"/jobs/{job_id}": {
            "job_id": job_id,
            "task_id": task_id,
            "status": "succeeded",
            "trial_ids": [trial_a, trial_b],
        },
        f"/trials/{trial_a}": {"trial_id": trial_a, "agent_name": "codex", "model_name": "gpt-6-luna", "rewards": []},
        f"/trials/{trial_b}": {
            "trial_id": trial_b,
            "agent_name": "claude-code",
            "model_name": "claude-sonnet-5-5",
            "rewards": [],
        },
        f"/tasks/{task_id}": {"org": "acme", "name": "widget", "capabilities": []},
    }

    class Recorded:
        """Serves each path's recorded body."""

        def json(self, path, **_):
            """The body recorded for *path*; NotFound for one not recorded, as RecordedApi answers."""
            if path not in responses:
                raise ra_fetch.NotFound(path)
            return responses[path]

    targets = [
        {"harness": "codex", "model_name": "gpt-6-luna"},
        {"harness": "claude-code", "model_name": "claude-sonnet-5-5"},
    ]
    found = {"group_id": group, "targets": targets, "dataset_id": "d1", "created_at": "2026-10-11T00:00:00Z"}
    index = ra_fetch.build_index(Recorded(), [found], [], None)

    ran = sorted((e["trial_id"], e["harness"], e["model"]) for e in index["executions"])
    assert ran == [(trial_a, "codex", "gpt-6-luna"), (trial_b, "claude-code", "claude-sonnet-5-5")]


def test_a_draft_run_in_a_job_selection_is_left_out_and_named():
    """A draft's run has no stored task to file it under: it is named, the rest analyzed."""
    draft, job_id, task_id = (
        "66666666-0000-0000-0000-000000000006",
        "77777777-0000-0000-0000-000000000007",
        "88888888-0000-0000-0000-000000000008",
    )
    trial_d, trial_j = "99999999-0000-0000-0000-000000000009", "aaaaaaaa-0000-0000-0000-00000000000a"
    responses = {
        f"/jobs/{draft}": {"job_id": draft, "task_id": None, "status": "succeeded", "trial_ids": [trial_d]},
        f"/jobs/{job_id}": {"job_id": job_id, "task_id": task_id, "status": "succeeded", "trial_ids": [trial_j]},
        f"/trials/{trial_d}": {"trial_id": trial_d, "agent_name": "codex", "model_name": "gpt-6-luna", "rewards": []},
        f"/trials/{trial_j}": {"trial_id": trial_j, "agent_name": "codex", "model_name": "gpt-6-luna", "rewards": []},
        f"/tasks/{task_id}": {"org": "acme", "name": "widget", "capabilities": []},
    }

    class Recorded:
        """Serves each path's recorded body."""

        def json(self, path, **_):
            """The body recorded for *path*; NotFound for one not recorded, as RecordedApi answers."""
            if path not in responses:
                raise ra_fetch.NotFound(path)
            return responses[path]

    index = ra_fetch.build_index(Recorded(), [], [draft, job_id], None)

    assert [e["job_id"] for e in index["executions"]] == [job_id]
    assert index["jobs_without_task"] == [draft]


@pytest.mark.parametrize(
    "case",
    json.loads((Path(__file__).parent / "fixtures" / "execution_outcomes.json").read_text()),
    ids=lambda case: case["name"],
)
def test_indexed_outcome_contract(case, tmp_path):
    """Share execution classification cases with the indexed browser projection."""
    assert ra_fetch.outcome_of(case["trial"], case["job_status"]) == case["outcome"]

    import ra_metrics

    class Api:
        """Return the API-projected outcome fixture."""

        def json(self, path):
            """Serve the selected retained trial."""
            return {"trial_id": path.rsplit("/", 1)[-1], **case["trial"]}

    entry = ra_fetch.job_executions(
        Api(), {"job_id": "j", "task_id": "t", "status": case["job_status"], "trial_ids": [TRIAL_PASSED_ONCE]}, None
    )[0]
    folder = tmp_path / "raw/missing"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps({"exception_info": {"exception_type": "AgentTimeoutError"}}))
    saved = ra_metrics.execution(tmp_path, entry)
    assert saved["outcome"] == case["outcome"]
    assert saved["reward"] == case["trial"].get("reward")


FIXTURES = Path(__file__).parent / "fixtures"
#: The ten V9 code-review tasks' /tasks/{id} and /tasks/{id}/tree bodies, probed 2026-10-27.
TREES = json.loads((FIXTURES / "task_trees.json").read_text())


def test_tasks_that_differ_only_in_grading_are_one_problem(tmp_path):
    """Analysis 599006a8 (2026-10-27): ge-d07 and ge-d07-llm-judge give the agent the same files and
    differ only in grading, so their habits are one problem's evidence; the other six differ."""
    (tmp_path / "responses.json").write_text(json.dumps(TREES))
    run = json.loads((FIXTURES / "analyses" / "599006a8" / "run.json").read_text())

    tasks = ra_fetch.file_tasks(ra_fetch.RecordedApi(tmp_path), run["executions"], list(run["tasks"]))

    assert {t: task["problem"] for t, task in tasks.items()} == {t: task["problem"] for t, task in run["tasks"].items()}
    by_name = {task["name"].split("/")[-1]: task["problem"] for task in tasks.values()}
    assert by_name["ge-d07"] == by_name["ge-d07-llm-judge"] and by_name["ge-x540"] == by_name["ge-x540-llm-judge"]
    assert len(set(by_name.values())) == 8


def test_each_task_of_a_problem_reports_the_page_they_share(tmp_path):
    """Analysis 599006a8: the task page opened ge-d07-llm-judge's own analysis, which never saw ge-d07's
    grader. Both tasks of the problem now point at its one page."""
    (tmp_path / "responses.json").write_text(json.dumps(TREES))
    run = json.loads((FIXTURES / "analyses" / "599006a8" / "run.json").read_text())

    tasks = ra_fetch.file_tasks(ra_fetch.RecordedApi(tmp_path), run["executions"], list(run["tasks"]))

    report = {task["name"].split("/")[-1]: task["report"] for task in tasks.values()}
    page = "sections/unclassified/tasks/ge-d07/codex-gpt-6-luna-max-d325115a/summary.md"
    assert report["ge-d07"] == report["ge-d07-llm-judge"] == page
    assert report["ge-x599"] == "sections/unclassified/tasks/ge-x599/codex-gpt-6-luna-max-d325115a/summary.md"


def test_a_task_whose_file_list_is_not_served_is_its_own_problem(api, out, capsys):
    """A tree the key cannot read (404) or one stored before layered bundles (409) leaves the task its
    own problem, and the fetch still finishes; a tree served over two pages is read whole."""
    ge_d07 = TREES[next(k for k in TREES if k.endswith("/tree") and TREES[k.removesuffix("/tree")]["name"] == "ge-d07")]
    paged = f"/tasks/{TASK_PASSED_ONCE}/tree"
    api.world[request_key(paged, {"limit": "500", "offset": "0"})] = {**ge_d07, "entries": ge_d07["entries"][:100]}
    api.world[request_key(paged, {"limit": "500", "offset": "100"})] = {**ge_d07, "entries": ge_d07["entries"][100:]}
    api.world[request_key(f"/tasks/{TASK_NEVER_PASSED}/tree", {"limit": "500", "offset": "0"})] = {"__status__": 409}

    code, _, index = fetch(out, capsys, EARLY)

    assert code == 0
    problems = {t: task["problem"] for t, task in index["tasks"].items()}
    expected = next(
        task["problem"]
        for task in json.loads((FIXTURES / "analyses" / "599006a8" / "run.json").read_text())["tasks"].values()
        if task["name"].endswith("/ge-d07")
    )
    assert problems[TASK_PASSED_ONCE] == expected
    assert problems[TASK_NEVER_PASSED] is None
    assert all(problems[t] is None for t in problems if t != TASK_PASSED_ONCE)


SYSTEM_STATE = re.compile(ra_fetch.load_config("fetch-rules.toml")["system_state_paths"])
TRIAL_FOLDER = "sha256-877351a28a67464d9df02ae4c__Xz47WCp"


@pytest.mark.parametrize(
    "path",
    [
        f"{TRIAL_FOLDER}/steps/tests/state/files/var/lib/apt/lists/x_Packages",
        f"{TRIAL_FOLDER}/state/files/usr/local/lib/python3.13/copyreg.pyc",
    ],
)
def test_a_state_records_system_files_are_left_on_the_platform(path):
    """A container state record's package trees are named, not downloaded."""
    row = {"path": path, "downloadable": True}

    assert ra_fetch.omit_reason(row, ARCHIVE_SUFFIXES, SYSTEM_STATE) == "system_state"


@pytest.mark.parametrize(
    "path",
    [
        f"{TRIAL_FOLDER}/steps/review/state/files/workspace/review/findings.json",
        f"{TRIAL_FOLDER}/steps/review/state/files/var/www/index.html",
        f"{TRIAL_FOLDER}/steps/review/state/files/etc/app.conf",
        f"{TRIAL_FOLDER}/steps/review/state/manifest.json",
        f"{TRIAL_FOLDER}/steps/review/agent/usr/notes.txt",
    ],
)
def test_the_agents_own_state_files_are_downloaded(path):
    """What the agent wrote stays evidence, in or out of a state record."""
    row = {"path": path, "downloadable": True}

    assert ra_fetch.omit_reason(row, ARCHIVE_SUFFIXES, SYSTEM_STATE) is None


def test_a_regraded_trials_agent_phase_build_log_is_fetched_live_and_from_a_recording(api, tmp_path, capsys):
    """#2281: a split-phase regrade leaves the agent image build log in the `phase=agent`
    tree; `fetch_trial` downloads that log alone and leaves plain trials unchanged."""
    regraded = "4d0bfd8c-04d1-4b74-9adf-d231307c4265"
    source = "sha256-4a9b592c4694636990fcb5769__qptkoUT"
    log_path = f"{source}/image-build-environment.jsonl"
    log_body = '{"event":"buildx","status":"failed","exit":1}\n'
    base_row = dict(WORLD[f"/trials/{regraded}/files"]["files"][0])
    api.world[request_key(f"/trials/{regraded}/files", {"phase": "agent"})] = {
        "files": [
            {**base_row, "path": "harbor.log", "size_bytes": 12},
            {**base_row, "path": f"{source}/exception.txt", "size_bytes": 48},
            {**base_row, "path": f"{source}/result.json", "size_bytes": 120},
            {**base_row, "path": log_path, "size_bytes": len(log_body)},
        ],
        "truncated": False,
        "directories": [],
        "omitted_unrecorded": 3,
    }
    api.world[request_key(f"/trials/{regraded}/files/download", {"path": log_path, "phase": "agent"})] = {
        "__text__": log_body
    }

    live = tmp_path / "live"
    live_code, _, live_index = fetch(live, capsys, EARLY)
    recorded = _recording(api.world, tmp_path / "inputs")
    replay = tmp_path / "replay"
    replay_code, _, replay_index = fetch(replay, capsys, EARLY, extra=("--recorded", str(recorded)))

    assert live_code == replay_code == 0
    assert replay_index == live_index
    entry = next(e for e in live_index["executions"] if e["trial_id"] == regraded)
    for root in (live, replay):
        folder = root / entry["files"]["dir"]
        assert (folder / log_path).read_text() == log_body
        assert not (folder / source / "exception.txt").exists()
        assert not (folder / source / "result.json").exists()
    assert "unrecorded" not in entry["files"]
    plain = next(e for e in live_index["executions"] if e["trial_id"] == TRIAL_PASSED_ONCE)
    assert plain["files"]["count"] == len(WORLD[f"/trials/{TRIAL_PASSED_ONCE}/files"]["files"])
    assert plain["files"]["complete"] is True and plain["files"]["omitted"] == []


def test_a_transient_agent_phase_listing_failure_leaves_the_execution_incomplete_until_retried(api, out, capsys):
    """A 5xx on `phase=agent` is not swallowed as `NotFound`: the execution stays incomplete
    (exit 1) so a rerun retries it and downloads the agent-phase build log."""
    regraded = "4d0bfd8c-04d1-4b74-9adf-d231307c4265"
    source = "sha256-4a9b592c4694636990fcb5769__qptkoUT"
    log_path = f"{source}/image-build-environment.jsonl"
    log_body = '{"event":"buildx","status":"failed","exit":1}\n'
    base_row = dict(WORLD[f"/trials/{regraded}/files"]["files"][0])
    listing_key = request_key(f"/trials/{regraded}/files", {"phase": "agent"})
    api.world[listing_key] = {"__status__": 503}
    api.world[request_key(f"/trials/{regraded}/files/download", {"path": log_path, "phase": "agent"})] = {
        "__text__": log_body
    }

    first_code, first_summary, first_index = fetch(out, capsys, EARLY)
    first_entry = next(e for e in first_index["executions"] if e["trial_id"] == regraded)
    assert first_code == 1
    assert first_summary["incomplete"] == [first_entry["execution_id"]]
    assert first_entry["files"]["complete"] is False

    api.world[listing_key] = {
        "files": [{**base_row, "path": log_path, "size_bytes": len(log_body)}],
        "truncated": False,
        "directories": [],
    }
    retry_code, retry_summary, retry_index = fetch(out, capsys, EARLY)
    retry_entry = next(e for e in retry_index["executions"] if e["trial_id"] == regraded)
    assert retry_code == 0
    assert retry_summary["incomplete"] == []
    assert retry_entry["files"]["complete"] is True
    assert (out / retry_entry["files"]["dir"] / log_path).read_text() == log_body


def test_a_truncated_agent_phase_listing_pages_each_directory_with_phase_agent(api, out, capsys):
    """A truncated `phase=agent` listing keeps `phase=agent` on every directory page
    and records any directory cut while still downloading the agent-phase build log."""
    regraded = "4d0bfd8c-04d1-4b74-9adf-d231307c4265"
    source = "sha256-4a9b592c4694636990fcb5769__qptkoUT"
    log_path = f"{source}/image-build-environment.jsonl"
    log_body = '{"event":"buildx","status":"failed","exit":1}\n'
    base_row = dict(WORLD[f"/trials/{regraded}/files"]["files"][0])
    route = f"/trials/{regraded}/files"
    api.world[request_key(route, {"phase": "agent"})] = {
        "files": [],
        "truncated": True,
        "directories": [],
    }
    api.world[request_key(route, {"directory": "", "phase": "agent"})] = {
        "files": [{**base_row, "path": "harbor.log", "size_bytes": 12}],
        "truncated": False,
        "directories": [source],
    }
    api.world[request_key(route, {"directory": source, "phase": "agent"})] = {
        "files": [{**base_row, "path": log_path, "size_bytes": len(log_body)}],
        "truncated": True,
        "directories": [],
    }
    api.world[request_key(f"/trials/{regraded}/files/download", {"path": log_path, "phase": "agent"})] = {
        "__text__": log_body
    }

    code, _, index = fetch(out, capsys, EARLY)
    entry = next(e for e in index["executions"] if e["trial_id"] == regraded)
    assert code == 0
    assert entry["files"]["complete"] is True
    assert {"path": f"{source}/", "size_bytes": None, "reason": "listing_cut"} in entry["files"]["omitted"]
    assert (out / entry["files"]["dir"] / log_path).read_text() == log_body
