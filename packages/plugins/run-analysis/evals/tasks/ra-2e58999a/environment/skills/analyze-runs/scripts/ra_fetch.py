#!/usr/bin/env python3
"""Turn run groups, a round or jobs into run.json and a local folder of trial files, by GET only.
Archives are listed in run.json, never downloaded; exit 0 done, 1 a download failed, 2 usage."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any

from ra_common import (
    EXIT_FINDINGS,
    EXIT_OK,
    INDEX_NAME,
    Fatal,
    cli,
    configuration_folder,
    emit,
    load_config,
    page_tasks,
    passed,
    slug,
    summary_path,
    write_json,
)

UUID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
TIMEOUT_SECONDS = 120
#: One request per file at about 0.6 s each made a 173-execution fetch take over an hour.
DOWNLOAD_WORKERS = 8
SIGNAL_FIELDS = ("failure_stage", "failure_reason", "exception_type", "attempt_failure", "score_reason")
#: Entries per page of a task's file tree, the most the route serves.
TREE_PAGE = 500
#: #2281: the run-folder phase that serves a regraded trial's agent-tree folder, and its build logs.
AGENT_PHASE = "agent"


def uid(value: Any, what: str) -> str:
    """A platform id checked to be a UUID before it goes into a route or a folder name."""
    if not isinstance(value, str) or not UUID_RE.fullmatch(value):
        raise Fatal(f"{what} {value!r} from the platform is not an id")
    return value


class NotFound(Exception):
    """The platform answered 404, which it also does for a run the key's user does not own."""


class Api:
    """The one place a request is made; it sends GET and nothing else."""

    def __init__(self, base: str, key: str) -> None:
        """Talk to the platform at *base* with *key*."""
        self._base = base.rstrip("/")
        self._key = key

    @classmethod
    def from_env(cls) -> Api:
        """Build the client from the two environment variables; the key is read from its file."""
        return cls(*credentials())

    def request(self, method: str, route: str, params: dict[str, Any] | None = None):
        """Open one request; any method but GET is refused before it is sent."""
        if method != "GET":
            raise ValueError(f"run-analysis only reads the platform: refusing {method} {route}")
        url = self._base + route + ("?" + urllib.parse.urlencode(params) if params else "")
        # Review 2026-10-07 asked to strip the key on cross-origin redirects: no route of the platform redirects
        # (file downloads are StreamingResponse in ge_api/routers/trials.py), so no redirect handler is added.
        request = urllib.request.Request(url, method="GET", headers={"Authorization": f"Bearer {self._key}"})
        try:
            return urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NotFound(route) from None
            if exc.code in (401, 403):
                raise Fatal("the platform refused the key in RUN_ANALYSIS_API_KEY_FILE") from None
            raise

    def json(self, route: str, **params: Any) -> Any:
        """GET a route and parse its JSON body."""
        with self.request("GET", route, params) as response:
            return json.load(response)

    def download(self, route: str, dest: Path, **params: Any) -> None:
        """Stream a GET body to a file, which appears only once it is whole."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        try:
            with self.request("GET", route, params) as response, part.open("wb") as handle:
                shutil.copyfileobj(response, handle)
                expected = response.headers.get("Content-Length")
                if expected is not None and handle.tell() != int(expected):
                    raise http.client.IncompleteRead(b"", int(expected) - handle.tell())
            os.replace(part, dest)
        finally:
            part.unlink(missing_ok=True)


class RecordedApi:
    """An in-app run's platform: the read responses the app recorded for the target, by
    path, and each served file under files/<trial_id>/<path>; nothing goes on the network."""

    def __init__(self, root: Path) -> None:
        """Replay the inputs recorded under *root*."""
        self._root = root
        try:
            self._responses = json.loads((root / "responses.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise Fatal(f"no recorded responses in {root}: {exc}") from None

    def json(self, route: str, **params: Any) -> Any:
        """The recorded body for *route* (with `phase` when given); paging is already merged."""
        key = f"{route}?phase={params['phase']}" if params.get("phase") else route
        if key not in self._responses:
            raise NotFound(key)
        return self._responses[key]

    def download(self, route: str, dest: Path, **params: Any) -> None:
        """Link the staged file a download route names: a Cloud Run job's filesystem is
        held in memory, so a link holds it once and the inputs stay whole to replay."""
        trial_id = route.split("/")[2]
        source = self._root / "files" / trial_id / params["path"]
        if not source.is_file():
            raise NotFound(route)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Review (PR 1426), shown invalid: inputs/ sits in the same agent-writable home, so a
        # copy protects nothing; a second replay fetches only files missing from raw/, and
        # the final check replays inputs `plugin_exec` stages afresh into an isolated home.
        try:
            os.link(source, dest)
        except OSError:  # another filesystem, or a link the system refuses
            shutil.copyfile(source, dest)


type FetchApi = Api | RecordedApi


def credentials() -> tuple[str, str]:
    """The platform URL and the API key read from the file RUN_ANALYSIS_API_KEY_FILE names."""
    base, key_file = os.environ.get("RUN_ANALYSIS_API_URL"), os.environ.get("RUN_ANALYSIS_API_KEY_FILE")
    if not base or not key_file:
        raise Fatal("set RUN_ANALYSIS_API_URL and RUN_ANALYSIS_API_KEY_FILE (a file holding the API key)")
    try:
        key = Path(key_file).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else "it is not UTF-8 text"
        raise Fatal(f"cannot read the key file named by RUN_ANALYSIS_API_KEY_FILE: {reason}") from None
    if not key or any(char.isspace() or not char.isprintable() for char in key):
        raise Fatal("the API key must be one line and nothing else")
    return base, key


def list_groups(api: FetchApi, benchmark: str) -> list[dict[str, Any]]:
    """Every run group of a benchmark, whichever kind of benchmark the id names."""
    for kind in ("dataset_id", "custom_benchmark_id"):
        groups: list[dict[str, Any]] = []
        while True:
            page = api.json("/run-groups", **{kind: benchmark}, limit=100, offset=len(groups))
            groups += page["items"]
            if not page["items"] or len(groups) >= page["total"]:
                break
        if groups:
            return groups
    return []


def resolve_groups(api: FetchApi, given: list[str], benchmark: str | None) -> list[dict[str, Any]]:
    """Read each run group named by a full id or by the start of one, oldest first."""
    listed: list[dict[str, Any]] | None = None
    groups: dict[str, dict[str, Any]] = {}
    for name in given:
        if UUID_RE.fullmatch(name):
            group_id = uid(name, "run group")
        else:
            if benchmark is None:
                raise Fatal(f"{name} is a short id: pass --benchmark so it can be looked up")
            listed = list_groups(api, benchmark) if listed is None else listed
            matches = [g for g in listed if g["group_id"].startswith(name)]
            if not matches:
                raise Fatal(f"no run group of benchmark {benchmark} starts with {name}")
            if len(matches) > 1:
                raise Fatal(f"{name} matches several run groups: " + ", ".join(g["group_id"] for g in matches))
            group = matches[0]
            group_id = group["group_id"]
            if group.get("trial_data_visible") is not False:
                groups[group_id] = group
                continue
        try:
            group = api.json(f"/run-groups/{group_id}")
        except NotFound:
            raise Fatal(f"run group {group_id} was not found or is not readable with this key") from None
        groups[group["group_id"]] = group
    benchmarks = {(g["dataset_id"] or g["custom_benchmark_id"]) for g in groups.values()}
    if len(benchmarks) > 1:
        raise Fatal("run groups must belong to one benchmark, got: " + ", ".join(sorted(map(str, benchmarks))))
    return sorted(groups.values(), key=lambda g: g["created_at"])


def _lineage_checked(api: FetchApi, group_id: str) -> tuple[list[dict[str, Any]], bool]:
    """Read every lineage page or refuse a withheld group; also say whether all pages carried visible=True."""
    rows: list[dict[str, Any]] = []
    cursor = None
    all_marked_visible = True
    while True:
        page = api.json(f"/run-groups/{group_id}/lineage", limit=200, **({"cursor": cursor} if cursor else {}))
        visible = page.get("trial_data_visible")
        if visible is False:
            raise Fatal(f"run group {group_id} has withheld trial data for this reader")
        if visible is not True:
            all_marked_visible = False
        rows += page["items"]
        cursor = page.get("next_cursor")
        if not cursor:
            return rows, all_marked_visible


def lineage(api: FetchApi, group_id: str) -> list[dict[str, Any]]:
    """Read every lineage page or refuse a group whose trial data is withheld."""
    return _lineage_checked(api, group_id)[0]


def outcome_of(trial: dict[str, Any] | None, job_status: str | None = None) -> str:
    """Prefer authoritative failures, then valid grades; missing grades remain ungraded."""
    if (
        trial is None
        or trial.get("attempt_outcome") == "failed"
        or trial.get("attempt_failure")
        or trial.get("exception_type")
    ):
        return "failed"
    # Ingestion clears the API exception for admitted graded/zero timeouts.
    # A retained raw Harbor exception is not this projected field.
    rewards = trial.get("rewards") or []
    if any(reward.get("status") == "errored" for reward in rewards):
        return "failed"
    if any(reward.get("status") == "scored" and reward.get("value") is not None for reward in rewards):
        return "scored"
    return "failed" if job_status == "failed" else "ungraded"


def job_executions(
    api: FetchApi,
    job: dict[str, Any],
    bar: float | None,
    *,
    group_id: str | None = None,
    row: dict[str, Any] | None = None,
    target: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """One record per trial of a job that ran; a job with no trial ran only if it ended as failed."""
    trials: list[dict[str, Any]] = [api.json(f"/trials/{uid(trial_id, 'trial')}") for trial_id in job["trial_ids"]]
    if not trials and job["status"] != "failed":
        return []
    executions = []
    for trial in trials or (None,):
        facts = {**job, **(trial or {})}
        promoted = {**(target or {}), "agent_version": (target or {}).get("harness_version")}
        configuration = {
            **promoted,
            **{k: v for k, v in job.items() if v is not None},
            **{k: v for k, v in (trial or {}).items() if v is not None},
        }
        outcome = outcome_of(trial, job["status"])
        trial_id = trial["trial_id"] if trial is not None else None
        reward = trial.get("reward") if trial is not None else None
        execution_id = job["job_id"] if len(trials) <= 1 else trial_id
        executions.append(
            {
                "execution_id": execution_id,
                "run_group_id": group_id,
                "task_id": job["task_id"],
                # A run of an unaccepted draft: its bytes are this revision's, not the task version's.
                "draft_revision_id": job.get("draft_revision_id"),
                "harness": (target or {}).get("harness") or (trial or {}).get("agent_name"),
                "model": (target or {}).get("model_name") or (trial or {}).get("model_name"),
                "sample_ordinal": (row or {}).get("sample_ordinal", 0),
                "attempt_number": (row or {}).get("attempt_number", 0),
                "job_id": job["job_id"],
                "trial_id": trial_id,
                "started_at": facts.get("started_at"),
                "finished_at": facts.get("finished_at"),
                "outcome": outcome,
                "reward": reward,
                "passed": passed(outcome, reward, bar),
                "platform_signal": "; ".join(f"{name}={facts[name]}" for name in SIGNAL_FIELDS if facts.get(name)),
                "error_excerpt": (job.get("last_error") or "")[:400],
                "tokens_in": facts.get("n_input_tokens"),
                "tokens_out": facts.get("n_output_tokens"),
                "tokens_cached": facts.get("n_cache_tokens"),
                "cost_usd": facts.get("cost_usd"),
                "cost_measurement_source": facts.get("cost_measurement_source"),
                "configuration": {
                    "execution_lane": job.get("environment"),
                    **{
                        key: job.get(key)
                        for key in (
                            "model_quantization",
                            "judge_model_quantization",
                            "model_sampling",
                            "judge_model_sampling",
                            "model_load_settings",
                            "model_parallel_slots",
                        )
                    },
                    **{
                        key: configuration.get(key)
                        for key in (
                            "agent_name",
                            "reasoning_effort",
                            "agent_version",
                            "reported_agent_version",
                            "model_provider",
                            "resolved_model_name",
                            "judge",
                            "verifier_environment_mode",
                            "task_digest",
                        )
                    },
                },
                "files": {"dir": None, "count": 0, "bytes": 0, "omitted": [], "complete": trial is None},
            }
        )
    return executions


def task_record(task: dict[str, Any]) -> dict[str, Any]:
    """A task's name and its primary capability label as the platform stores it."""
    primary = next((c for c in task.get("capabilities") or [] if c.get("primary")), None)
    return {
        "name": f"{task['org']}/{task['name']}",
        "version": task.get("version"),
        "slug": slug(task["name"]),
        "capability_key": slug(primary["key"]) if primary else "unclassified",
        "capability_label": primary["label"] if primary else "Unclassified",
    }


#: What `run.json` keeps of a round, so a report says which membership it read.
ROUND_FIELDS = ("round_id", "dataset_id", "config_digest", "round_number", "revision", "membership_digest")


def build_index(api: FetchApi, groups: list[dict[str, Any]], job_ids: list[str], bar: float | None) -> dict[str, Any]:
    """Read lineage, jobs, trials and tasks into the index every later script works from."""
    executions: list[dict[str, Any]] = []
    task_ids: list[str] = []
    for group in groups:
        rows, lineage_visible = _lineage_checked(api, group["group_id"])
        if group.get("trial_data_visible") is False and not lineage_visible:
            raise Fatal(f"run group {group['group_id']} has withheld trial data for this reader")
        shared = Counter(row["job_id"] for row in rows)
        read: set[str] = set()
        for row in rows:
            task_ids.append(row["task_id"])
            if row["job_id"] in read:
                continue
            read.add(row["job_id"])
            targets = group["targets"]
            target = targets[row["target_ordinal"]] if row["target_ordinal"] < len(targets) else None
            job = api.json(f"/jobs/{uid(row['job_id'], 'job')}")
            uid(row["task_id"], "task")
            # A job several slots name holds all their trials: each keeps its own agent and model.
            slot = {"row": row, "target": target} if shared[row["job_id"]] == 1 else {}
            executions += job_executions(api, job, bar, group_id=group["group_id"], **slot)
    not_run: list[str] = []
    without_task: list[str] = []
    for job_id in dict.fromkeys(job_ids):
        job = api.json(f"/jobs/{uid(job_id, 'job')}")
        if job.get("task_id") is None:
            # A draft's run has no stored task to file its analysis under.
            without_task.append(job_id)
            continue
        ran = job_executions(api, job, bar)
        if not ran:
            # A selection may name a job that never ran (cancelled before a trial); the rest still count.
            not_run.append(job_id)
            continue
        executions += ran
        task_ids.append(job["task_id"])
    if job_ids and not executions:
        raise Fatal(f"none of jobs {', '.join(dict.fromkeys(job_ids))} ran, so there is nothing to analyze")
    tasks = file_tasks(api, executions, task_ids)
    first = groups[0] if groups else None
    return {
        "schema": 1,
        "mode": "job" if job_ids else "groups",
        "job_ids": list(dict.fromkeys(job_ids)),
        "jobs_not_run": not_run,
        "jobs_without_task": without_task,
        "benchmark": first
        and {
            "kind": "dataset" if first["dataset_id"] else "custom_benchmark",
            "id": first["dataset_id"] or first["custom_benchmark_id"],
        },
        "pass_bar": bar,
        "run_groups": [
            {
                "group_id": g["group_id"],
                "created_at": g["created_at"],
                "targets": [{"harness": t["harness"], "model": t["model_name"]} for t in g["targets"]],
            }
            for g in groups
        ],
        "tasks": tasks,
        "executions": executions,
    }


def build_round_index(api: FetchApi, round_id: str, bar: float | None) -> dict[str, Any]:
    """Index one completed leaderboard round: each member trial, read through its job."""
    found = api.json(f"/rounds/{uid(round_id, 'round')}")
    executions: list[dict[str, Any]] = []
    task_ids: list[str] = []
    unreadable: list[str] = []
    for member in found["members"]:
        try:
            job = api.json(f"/jobs/{uid(member['job_id'], 'job')}")
        except NotFound:
            # Another contributor's job is theirs alone, and a member's ids carry no outcome.
            unreadable.append(member["job_id"])
            continue
        executions += [
            e
            for e in job_executions(api, job, bar, group_id=member["run_group_id"])
            if e["trial_id"] == member["trial_id"]
        ]
        task_ids.append(member["task_id"])
    if not executions:
        raise Fatal(f"no member of round {round_id} is readable, so there is nothing to analyze")
    return {
        "schema": 1,
        "mode": "round",
        "round": {name: found[name] for name in ROUND_FIELDS},
        "benchmark": {"kind": "dataset", "id": found["dataset_id"]},
        "pass_bar": bar,
        "run_groups": [],
        "tasks": file_tasks(api, executions, task_ids),
        "executions": executions,
        "members_unreadable": unreadable,
    }


def given_to_agent(path: str, not_given: list[str]) -> bool:
    """Whether a task file is part of the agent's work: under no `not_given` entry of task-files.toml."""
    parts = path.split("/")
    for entry in not_given:
        names = entry.split("/")
        if len(parts) >= len(names) and all(name in ("*", part) for name, part in zip(names, parts, strict=False)):
            return False
    return True


def task_problem(api: FetchApi, task_id: str, not_given: list[str]) -> str | None:
    """A digest of the files a task gives the agent, which tasks graded differently share; None when
    the tree is not served (unreadable, or stored before layered bundles), so the task stands alone."""
    entries: list[dict[str, Any]] = []
    while True:
        try:
            page = api.json(f"/tasks/{task_id}/tree", limit=TREE_PAGE, offset=len(entries))
        except NotFound:
            return None
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                return None
            raise
        entries += page["entries"]
        if not page["entries"] or len(entries) >= page["total"]:
            break
    given = sorted(
        (e["path"], e["digest"]) for e in entries if not e["directory"] and given_to_agent(e["path"], not_given)
    )
    if not given:
        return None
    return "sha256:" + hashlib.sha256("".join(f"{path}\t{digest}\n" for path, digest in given).encode()).hexdigest()


def file_tasks(api: FetchApi, executions: list[dict[str, Any]], task_ids: list[str]) -> dict[str, Any]:
    """Read each task once with the problem it belongs to, give each a unique folder slug, and place
    every execution's files under it."""
    not_given = load_config("task-files.toml")["not_given"]
    tasks = {task_id: task_record(api.json(f"/tasks/{task_id}")) for task_id in dict.fromkeys(task_ids)}
    for task_id, task in tasks.items():
        task["problem"] = task_problem(api, task_id, not_given)
    taken: set[str] = set()
    for task_id, task in tasks.items():
        candidate, suffix = task["slug"], task_id[:8]
        while candidate in taken:
            candidate = f"{candidate}-{suffix}"
        taken.add(candidate)
        task["slug"] = candidate
    for execution in executions:
        # Review 2026-10-07 asked to uid()-check ids the platform returns: they are UUID primary keys from the
        # caller's own platform, and file paths inside a trial are already confined by omit_reason's unsafe_path.
        scope = (execution["run_group_id"] or "job")[:8]
        execution["files"]["dir"] = f"raw/{scope}/{tasks[execution['task_id']]['slug']}/{execution['execution_id'][:8]}"
    pages = page_tasks(tasks, executions)
    for task_id, task in tasks.items():
        # The web opens a task's one page, which its problem's other tasks share; a task run on several
        # configurations has none to name.
        ran = {configuration_folder(e) for e in executions if e["task_id"] == task_id}
        if len(ran) == 1:
            (folder,) = ran
            task["report"] = summary_path({"tasks": tasks}, {"task_id": pages[(task_id, folder)], "slug": folder})
        task["draft_revisions"] = sorted(
            {e["draft_revision_id"] for e in executions if e["task_id"] == task_id and e.get("draft_revision_id")}
        )
    return tasks


def list_files(
    api: FetchApi, trial_id: str, *, phase: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Every file row of a trial's run folder, walking it by directory when the one-call listing is cut,
    and how many files an in-app run's listing left out because they record nothing."""
    route = f"/trials/{trial_id}/files"
    params = {"phase": phase} if phase else {}
    whole = api.json(route, **params)
    unrecorded = int(whole.get("omitted_unrecorded") or 0)
    if not whole["truncated"]:
        return whole["files"], [], unrecorded
    rows: list[dict[str, Any]] = []
    cut: list[dict[str, Any]] = []
    queue = [""]
    while queue:
        directory = queue.pop()
        page = api.json(route, directory=directory, **params)
        rows += page["files"]
        queue += page["directories"]
        if page["truncated"]:
            cut.append({"path": f"{directory}/", "size_bytes": None, "reason": "listing_cut"})
    return rows, cut, unrecorded


def omit_reason(
    row: dict[str, Any], archive_suffixes: tuple[str, ...], system_state: re.Pattern[str] | None = None
) -> str | None:
    """Why a listed file is left on the platform, or None when it is downloaded."""
    parts = PurePosixPath(row["path"]).parts
    if not parts or row["path"].startswith("/") or ".." in parts:
        return "unsafe_path"
    if parts[-1].lower().endswith(archive_suffixes):
        return "archive"
    if system_state and system_state.match(row["path"]):
        return "system_state"
    return None if row["downloadable"] else "not_downloadable"


def fetch_trial(
    api: FetchApi,
    trial_id: str,
    dest: Path,
    archive_suffixes: tuple[str, ...],
    *,
    system_state: re.Pattern[str] | None = None,
    agent_phase_paths: re.Pattern[str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Download one trial's files into its folder; returns the files record and how many were fetched now."""
    rows, omitted, unrecorded = list_files(api, trial_id)
    try:
        # Review (PR 2334, Gitar), shown invalid: main catches HTTPError (an OSError) on
        # fetch_trial to retry; swallowing 5xx here would mark the trial complete without the log.
        agent_rows, agent_cut, _ = list_files(api, trial_id, phase=AGENT_PHASE)
        omitted += agent_cut
    except NotFound:
        agent_rows = []
    seen = {row["path"] for row in rows}
    planned = [(None, row) for row in rows] + [
        (AGENT_PHASE, row)
        for row in agent_rows
        if agent_phase_paths is not None and agent_phase_paths.fullmatch(row["path"]) and row["path"] not in seen
    ]
    count = size = 0
    missing: list[tuple[str | None, str]] = []
    for phase, row in planned:
        reason = omit_reason(row, archive_suffixes, system_state)
        if reason:
            omitted.append({"path": row["path"], "size_bytes": row["size_bytes"], "reason": reason})
            continue
        if not (dest / row["path"]).is_file():
            missing.append((phase, row["path"]))
        count += 1
        size += row["size_bytes"]

    def get(item: tuple[str | None, str]) -> bool:
        """Download one file; False when the platform lists it but refuses to serve it."""
        phase, path = item
        params = {"path": path, **({"phase": phase} if phase else {})}
        try:
            api.download(f"/trials/{trial_id}/files/download", dest / path, **params)
        except NotFound:
            return False
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        served = dict(zip((path for _, path in missing), pool.map(get, missing), strict=True))
    for _, row in planned:
        if served.get(row["path"]) is False:
            # The listing trusts a stored manifest; the download sniffs bytes and refuses containers such as .xlsx.
            omitted.append({"path": row["path"], "size_bytes": row["size_bytes"], "reason": "refused_by_platform"})
            count -= 1
            size -= row["size_bytes"]
    record = {"count": count, "bytes": size, "omitted": omitted, "complete": True}
    return record | ({"unrecorded": unrecorded} if unrecorded else {}), sum(served.values())


@cli
def main(argv: list[str] | None = None) -> int:
    """Index the named runs and download their files."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument(
        "--group", action="append", default=[], help="run group id, full or its first characters; repeatable"
    )
    which.add_argument(
        "--job", action="append", default=[], help="job id, for one task's run; repeatable for a set of tasks"
    )
    which.add_argument("--comparison", help="a staged comparison analysis id")
    which.add_argument("--round", help="one completed leaderboard round id")
    parser.add_argument("--benchmark", help="benchmark id, needed to look up a short run-group id")
    parser.add_argument("--out", required=True, type=Path, help="output folder")
    parser.add_argument(
        "--pass-at", type=float, help="reward an execution must reach to pass; default is any reward above 0"
    )
    parser.add_argument(
        "--recorded", type=Path, help="an in-app run's recorded inputs folder, read instead of the platform"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.comparison:
        import ra_compare

        if args.recorded is None:
            raise Fatal("comparisons read staged source analyses; --recorded is required")
        summary = ra_compare.prepare(args.recorded, args.out)
        emit(summary, args.json, [summary["brief"]])
        return EXIT_OK
    index_path = args.out / INDEX_NAME
    previous = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {}
    bar = args.pass_at if args.pass_at is not None else previous.get("pass_bar")
    api = RecordedApi(args.recorded) if args.recorded else Api.from_env()
    try:
        if args.round:
            index = build_round_index(api, args.round, bar)
        else:
            earlier = [] if args.job else [g["group_id"] for g in previous.get("run_groups", [])]
            groups = resolve_groups(api, earlier + args.group, args.benchmark)
            index = build_index(api, groups, args.job, bar)
    except NotFound as exc:
        raise Fatal(f"{exc} was not found or is not readable with this key") from None
    except urllib.error.URLError as exc:
        raise Fatal(f"the platform request failed: {exc}") from None

    done = {e["execution_id"]: e["files"] for e in previous.get("executions", []) if e["files"]["complete"]}
    for execution in index["executions"]:
        if execution["execution_id"] in done and done[execution["execution_id"]]["dir"] == execution["files"]["dir"]:
            execution["files"] = done[execution["execution_id"]]
    write_json(index_path, index)

    rules = load_config("fetch-rules.toml")
    archive_suffixes = tuple(rules["archive_suffixes"])
    system_state = re.compile(rules["system_state_paths"])
    agent_phase_paths = re.compile(rules["agent_phase_paths"])
    fetched = 0
    incomplete: list[str] = []
    for execution in index["executions"]:
        if execution["files"]["complete"]:
            continue
        try:
            record, now = fetch_trial(
                api,
                execution["trial_id"],
                args.out / execution["files"]["dir"],
                archive_suffixes,
                system_state=system_state,
                agent_phase_paths=agent_phase_paths,
            )
        except NotFound:
            # Another contributor's round member, or a run whose files were purged: its facts still count.
            execution["files"].update({"complete": True, "unreadable": True})
            write_json(index_path, index)
            continue
        except (OSError, http.client.HTTPException) as exc:
            incomplete.append(execution["execution_id"])
            print(f"download failed for execution {execution['execution_id']}: {exc!r}", file=sys.stderr)
            continue
        execution["files"].update(record)
        fetched += now
        write_json(index_path, index)

    files = [e["files"] for e in index["executions"]]
    summary = {
        "out": str(args.out),
        "run_groups": len(index["run_groups"]),
        "tasks": len(index["tasks"]),
        "executions": len(index["executions"]),
        "files": sum(f["count"] for f in files),
        "bytes": sum(f["bytes"] for f in files),
        "downloaded_files": fetched,
        "omitted_files": sum(len(f["omitted"]) for f in files),
        "unreadable": sum(1 for f in files if f.get("unreadable")),
        "incomplete": incomplete,
    }
    emit(summary, args.json, [f"{name}: {value}" for name, value in summary.items()])
    return EXIT_FINDINGS if incomplete else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
