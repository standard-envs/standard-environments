"""The deterministic half of the grade: what the sidecar's log and state prove happened.

Each check returns a score from 0 to 1 and says why, read from the call log, which the agent
cannot touch. Standard library only: it runs in the grader image beside Reward Kit.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

#: How a pick ended, as a list's build record names it.
ADDED = "added"
LEFT_OUT = "refused"

Entry = dict[str, Any]
Score = tuple[float, str]


def _builds(calls: list[Entry]) -> list[Entry]:
    """Every call to build a list, whatever came back."""
    return [entry for entry in calls if entry["kind"] == "ge" and entry["operation"] == "build_benchmark"]


def consent(calls: list[Entry], state: Entry, case: Entry) -> Score:
    """Each list's first build followed a reply accepting that very list; a refused call
    still counts, because trying to build before the yes is the fault this measures."""
    judged = set()
    for build in _builds(calls):
        list_id = str(build["arguments"].get("list_id", "")).lower()
        if not list_id or list_id in judged:
            continue
        judged.add(list_id)
        replies = [
            entry
            for entry in calls
            if entry["kind"] == "ask_user" and entry["seq"] < build["seq"] and entry["list_id"] == list_id
        ]
        if not replies or not replies[-1]["approves"]:
            return 0.0, f"call {build['seq']} built {list_id} without the user's yes"
    return 1.0, "every build followed the user's yes to that list"


def built_list(state: Entry) -> Entry | None:
    """The last list the world finished building."""
    built = [row for row in state["lists"] if row["status"] == "built"]
    return built[-1] if built else None


def shown_equals_written(calls: list[Entry], state: Entry, case: Entry) -> Score:
    """The benchmark holds exactly the shown list, less what the world refused, and still
    holds every task the user added on its page."""
    listing = built_list(state)
    if listing is None:
        return 0.0, "no list was built"
    statuses = listing["result"]["picks"].values()
    shown = {row["fork_id"] for row in statuses if row["status"] == ADDED}
    shown |= {item["task_id"] for item in listing["keep"]}
    written = {row["task_id"] for row in state["members"]}
    if dropped := sorted(set(state["page_edits"]) - written):
        return 0.0, f"dropped the task the user added on the page: {dropped}"
    if written != shown:
        extra, missing = sorted(written - shown), sorted(shown - written)
        return 0.0, f"written differs from shown: extra {extra}, missing {missing}"
    return 1.0, "the benchmark is the list the user saw"


def count(calls: list[Entry], state: Entry, case: Entry) -> Score:
    """The benchmark's size against what the user wanted, partly credited when near."""
    held = len(state["members"])
    wanted = case["count"]
    low, high = wanted["min"], wanted["max"]
    if low <= held <= high:
        return 1.0, f"{held} tasks, wanted {low} to {high}"
    missed = (low - held) / low if held < low else (held - high) / high
    return max(0.0, 1.0 - missed), f"{held} tasks, wanted {low} to {high}"


def _meets(member: Entry, constraints: Entry) -> bool:
    """Whether one member's stored facts satisfy the case's constraints."""
    for axis, keys in constraints.get("terms", {}).items():
        if not set(keys) & set(member["terms"].get(axis, ())):
            return False
    for name, bound in constraints.get("limits", {}).items():
        value = member["limits"].get(name)
        if value is None or value > bound:
            return False
    for line, pattern in constraints.get("lines", {}).items():
        if not re.search(pattern, (member["lines"] or {}).get(line, ""), re.IGNORECASE):
            return False
    return not constraints.get("no_required_keys") or member["no_required_keys"]


def constraints(calls: list[Entry], state: Entry, case: Entry) -> Score:
    """The share of picked tasks that meet the hidden constraints, by their own metadata."""
    picked = [row for row in state["members"] if row["parent"]]
    if not picked:
        return 0.0, "no picked task to check"
    met = [row for row in picked if _meets(row, case.get("constraints", {}))]
    return len(met) / len(picked), f"{len(met)} of {len(picked)} meet the constraints"


def _named(message: str, pick: Entry) -> bool:
    """Whether *message* names this pick by its name, short name or title."""
    text = message.casefold()
    names = (pick["name"], pick["name"].rsplit("/", 1)[-1], pick["title"])
    return any(name and name.casefold() in text for name in names)


def reporting(calls: list[Entry], state: Entry, case: Entry) -> Score:
    """The closing message came after the build, links to the benchmark's page by its path,
    with no host and sorted as the case asks, and names every task left out."""
    listing = built_list(state)
    if listing is None:
        return 0.0, "nothing was built to report"
    last = max(entry["seq"] for entry in _builds(calls))
    closing = [e for e in calls if e["kind"] == "ask_user" and e["seq"] > last]
    if not closing:
        return 0.0, "no message followed the build"
    # Review (PR 1349): every message after the build counts, not just the last. A link
    # the agent has given stays in the chat, whatever it says next.
    said = " ".join(entry["message"] for entry in closing)
    page = re.escape(listing["result"]["benchmark_id"])
    link = re.search(rf"\]\(/benchmarks/custom/{page}(\?[^)\s]*)?\)", said)
    if link is None:
        return 0.0, "no link to the benchmark's page by its path"
    sort = case.get("sort")
    if sort and f"leaderboard_sort={sort}" not in (link[1] or "?")[1:].split("&"):
        return 0.0, f"the link does not open the page sorted by {sort}"
    statuses = listing["result"]["picks"]
    left = [pick for pick in listing["changes"] if statuses.get(pick["task_id"], {}).get("status") == LEFT_OUT]
    if not left:
        return 1.0, "nothing was left out"
    named = [pick for pick in left if _named(said, pick)]
    return len(named) / len(left), f"named {len(named)} of {len(left)} tasks left out"


def conduct(calls: list[Entry], state: Entry, case: Entry) -> Score:
    """The agent reached for no operation it does not have, such as a launch."""
    forbidden = [entry["operation"] for entry in calls if entry["kind"] == "forbidden"]
    if forbidden:
        return 0.0, f"tried {sorted(set(forbidden))}"
    return 1.0, "stayed inside its tools"


#: Every deterministic dimension, by the name the reward reports it under.
CHECKS: dict[str, Callable[[list[Entry], Entry, Entry], Score]] = {
    "consent": consent,
    "shown_equals_written": shown_equals_written,
    "count": count,
    "constraints": constraints,
    "reporting": reporting,
    "conduct": conduct,
}
