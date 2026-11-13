"""Read run metadata from each agent CLI's own session record. Standard library only."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path


@dataclass(frozen=True)
class RunMeta:
    """What the agent CLI's own record says about a run."""

    model: str | None
    effort: str | None
    cli_version: str | None
    sandbox: str | None
    subagents: tuple[str, ...]
    usage: dict | None = None


def _first_payload(path: Path) -> dict:
    """Payload of the first line of a rollout, or an empty dict when unreadable."""
    try:
        with path.open() as fh:
            return json.loads(fh.readline()).get("payload", {})
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def _joined(values: set[str]) -> str | None:
    """One value as is, several joined so a mismatch cannot hide, none as None."""
    return ",".join(sorted(values)) or None


class RolloutActivity:
    """When one Codex run last wrote anything: the main agent's rollout or a sub-agent's.

    The main agent prints nothing while it waits for its sub-agents, so its output alone cannot
    tell a working run from a stalled one. Their rollout files can: each grows as its agent works.
    """

    def __init__(self, env: dict[str, str]) -> None:
        """Remember where this run's sessions are written."""
        self.sessions = Path(env["CODEX_HOME"]) / "sessions"
        self.family: set[Path] = set()
        self.strangers: set[Path] = set()

    def latest(self, events: list[dict]) -> float | None:
        """Newest modification time among the run's rollouts, or None before the run has any."""
        thread = next(
            (e.get("thread_id") for e in list(events) if e.get("type") == "thread.started"), None
        )
        if not thread:
            return None
        today = date.today()
        for day in (today - timedelta(days=1), today, today + timedelta(days=1)):
            for path in (self.sessions / f"{day:%Y/%m/%d}").glob("rollout-*.jsonl"):
                if path in self.family or path in self.strangers:
                    continue
                meta = _first_payload(path)
                if thread in (meta.get("id"), meta.get("parent_thread_id")):
                    self.family.add(path)
                elif meta:  # an unreadable first line may only be half written; look again later
                    self.strangers.add(path)
        times = []
        for path in self.family:
            try:
                times.append(path.stat().st_mtime)
            except OSError:
                continue
        return max(times, default=None)


TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
                "reasoning_output_tokens", "total_tokens")  # fmt: skip


def _read_usage(paths: dict[str, Path]) -> dict | None:
    """Tokens per session and the subscription allowance reading, from token_count lines.

    A session's figure is its last running total. The allowance is the first and the last
    reading by timestamp across every session of the run. None when no line carries usage.
    """
    sessions: dict[str, dict[str, int]] = {}
    readings: list[tuple[str, dict, str | None]] = []
    for name, path in paths.items():
        with path.open() as fh:
            for line in fh:
                if '"token_count"' not in line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = item.get("payload") or {}
                total = (payload.get("info") or {}).get("total_token_usage")
                if isinstance(total, dict):
                    sessions[name] = {f: int(total.get(f) or 0) for f in TOKEN_FIELDS}
                limits = payload.get("rate_limits") or {}
                if isinstance(limits.get("primary"), dict):
                    stamp = str(item.get("timestamp") or "")
                    readings.append((stamp, limits["primary"], limits.get("plan_type")))
    if not sessions:
        return None
    usage: dict = {
        "sessions": sessions,
        "total": {f: sum(s[f] for s in sessions.values()) for f in TOKEN_FIELDS},
        "allowance": None,
    }
    if readings:
        readings.sort(key=lambda r: r[0])
        usage["allowance"] = {
            "window_minutes": readings[-1][1].get("window_minutes"),
            "used_percent_first": readings[0][1].get("used_percent"),
            "used_percent_last": readings[-1][1].get("used_percent"),
            "plan_type": readings[-1][2],
        }
    return usage


def parse_codex_rollout(events: list[dict], env: dict[str, str]) -> RunMeta | None:
    """Find the root rollout of the run's thread under CODEX_HOME and read its metadata.

    Model, effort and sandbox come from turn_context lines, the CLI version from the first
    session_meta line, and subagent names from the agent_path of child rollouts whose
    parent_thread_id is the root thread. Returns None when no rollout is found.
    """
    thread = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
    if not thread:
        return None
    sessions = Path(env["CODEX_HOME"]) / "sessions"
    roots = sorted(sessions.glob(f"*/*/*/rollout-*-{thread}.jsonl"))
    if not roots:
        return None
    root = roots[0]
    day = date(*(int(p) for p in root.parent.parts[-3:]))
    days = [root.parent, sessions / f"{day + timedelta(days=1):%Y/%m/%d}"]
    models, efforts, sandboxes = set(), set(), set()
    for line in root.read_text().splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("type") != "turn_context":
            continue
        payload = item.get("payload", {})
        models.add(payload.get("model"))
        efforts.add(payload.get("effort"))
        sandboxes.add((payload.get("sandbox_policy") or {}).get("type"))
    subagents = set()
    paths = {"main": root}
    for folder in days:
        for path in folder.glob("rollout-*.jsonl"):
            meta = _first_payload(path)
            if meta.get("parent_thread_id") == thread and meta.get("agent_path"):
                name = meta["agent_path"].rsplit("/", 1)[-1]
                subagents.add(name)
                paths.setdefault(name, path)
    return RunMeta(
        model=_joined(models - {None}),
        effort=_joined(efforts - {None}),
        cli_version=_first_payload(root).get("cli_version"),
        sandbox=_joined(sandboxes - {None}),
        subagents=tuple(sorted(subagents)),
        usage=_read_usage(paths),
    )


def _claude_init(events: list[dict]) -> dict | None:
    """The `system`/`init` event Claude Code prints first: session id, model, version."""
    return next(
        (e for e in list(events) if e.get("type") == "system" and e.get("subtype") == "init"), None
    )


def _claude_records(init: dict, env: dict[str, str]) -> list[Path]:
    """The session's record files under the run's own HOME, one folder per start directory."""
    projects = Path(env["HOME"]) / ".claude" / "projects"
    return sorted(projects.glob(f"*/{init.get('session_id')}.jsonl"))


class ClaudeActivity:
    """When one Claude Code run last wrote to its session record."""

    def __init__(self, env: dict[str, str]) -> None:
        """Remember the run's environment, which names its HOME."""
        self.env = env

    def latest(self, events: list[dict]) -> float | None:
        """Newest modification time of the session's records, or None before it has any."""
        init = _claude_init(events)
        times = []
        for path in _claude_records(init, self.env) if init else []:
            try:
                times.append(path.stat().st_mtime)
            except OSError:
                continue
        return max(times, default=None)


def _claude_usage(result: dict) -> dict | None:
    """The result event's token counts in the fields a Codex run reports; None without them."""
    spent = result.get("usage")
    if not isinstance(spent, dict):
        return None
    cached = int(spent.get("cache_read_input_tokens") or 0)
    read = int(spent.get("input_tokens") or 0) + int(spent.get("cache_creation_input_tokens") or 0)
    written = int(spent.get("output_tokens") or 0)
    thought = int((spent.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
    counts = (read + cached, cached, written, thought, read + cached + written)
    main = dict(zip(TOKEN_FIELDS, counts, strict=True))
    return {"sessions": {"main": main}, "total": dict(main), "allowance": None}


def parse_claude_session(events: list[dict], env: dict[str, str]) -> RunMeta | None:
    """Read a Claude Code run's metadata from its printed events and its session record.

    The model, CLI version and permission mode come from the `init` event; the effort is on the
    record's assistant lines only, with the model each asked for. None when no `init` was printed.
    """
    init = _claude_init(events)
    if init is None:
        return None
    models, efforts = {init.get("model")}, set()
    versions = {init.get("claude_code_version")}
    for path in _claude_records(init, env):
        for line in path.read_text().splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item.get("type") != "assistant":
                continue
            models.add(item.get("requestedModel"))
            efforts.add(item.get("effort"))
            versions.add(item.get("version"))
    result = next((e for e in reversed(list(events)) if e.get("type") == "result"), {})
    return RunMeta(
        model=_joined(models - {None}),
        effort=_joined(efforts - {None}),
        cli_version=_joined(versions - {None}),
        sandbox=init.get("permissionMode"),
        subagents=(),
        usage=_claude_usage(result),
    )


def _agy_init(events: list[dict]) -> dict | None:
    """The `init` event agy prints first; its `init` field names the model."""
    return next((e for e in list(events) if e.get("event") == "init"), None)


class AgyActivity:
    """When one Antigravity run last wrote under its own home's conversation folders."""

    def __init__(self, env: dict[str, str]) -> None:
        """Remember the run's environment, which names its HOME."""
        self.env = env

    def latest(self, events: list[dict]) -> float | None:
        """Newest modification time under the home's `brain` folder, or None before any."""
        times = []
        # Review (PR 1816): this is read by the launcher's existing idle watch, the liveness check
        # that stops a stalled child, as the Codex and Claude Code readers are; no new timer.
        # Each reviewer has a home of its own, so every conversation in it is this run's.
        for path in (Path(self.env["HOME"]) / ".gemini" / "antigravity-cli" / "brain").rglob("*"):
            try:
                times.append(path.stat().st_mtime)
            except OSError:
                continue
        return max(times, default=None)


def _agy_usage(result: dict) -> dict | None:
    """The result event's token counts in the fields a Codex run reports; None without them."""
    spent = result.get("usage")
    if not isinstance(spent, dict):
        return None
    names = ("input_tokens", "cache_read_tokens", "output_tokens", "thinking_tokens",
             "total_tokens")  # fmt: skip
    main = dict(zip(TOKEN_FIELDS, (int(spent.get(n) or 0) for n in names), strict=True))
    return {"sessions": {"main": main}, "total": dict(main), "allowance": None}


def parse_agy_stream(events: list[dict], env: dict[str, str]) -> RunMeta | None:
    """Read an Antigravity run's model, permission mode and tokens from its printed stream.

    agy 1.4.2 prints neither its effort nor its version (probed 2026-11-12), so both stay None.
    """
    init = _agy_init(events)
    if init is None:
        return None
    said = init.get("init") or {}
    results = (e.get("result") for e in reversed(list(events)) if e.get("event") == "result")
    return RunMeta(
        model=said.get("model"),
        effort=None,
        cli_version=None,
        sandbox=said.get("permission_mode"),
        subagents=(),
        usage=_agy_usage(next(results, None) or {}),
    )
