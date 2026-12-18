"""Run the task's declared team roles in separate sandboxes, in order."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from multi_agent_harness.harbor.agent import (
    CLAUDE_MANAGED_DIR,
    GIT_CREDENTIALS,
    HANDOFF,
    LOGS,
    SECRETS,
    _admin,
    clone_script,
)
from multi_agent_harness.harbor.hubruntime import TEAM_GIT, VENV_BIN
from multi_agent_harness.harbor.orchestration import PEER, Orchestration
from pydantic import BaseModel, Field, FiniteFloat

from ge_core.harbor.team_environment import ROLE_RELAY_STRATEGY

if TYPE_CHECKING:
    from multi_agent_harness.harbor.agent import TeamAgent

_HUB_GIT = f"git -c safe.directory='*' --git-dir={TEAM_GIT}"
_COMMIT_AS = "-c user.name=team-hub -c user.email=hub@team.local"
_POLICY = f"{TEAM_GIT}/role-prefixes.json"
# Review note: this raw string holds single backslashes, and the hub runs each command
# as one `sh -c` argument, so awk gets `\/` and `\.`; mawk and busybox awk accept it.
_CACHE_DIRS = r"\/(__pycache__|\.pytest_cache|node_modules)\/"
_PATH_PART = re.compile(r"[a-zA-Z0-9_.-]+")
# Harness paths in each seat that no clear may touch, besides the seat's mounts.
_PROTECTED = (SECRETS, HANDOFF, LOGS, CLAUDE_MANAGED_DIR)
_MOUNTS = "/proc/self/mountinfo"
_MOUNT_ESCAPES = str.maketrans(
    {" ": r"\040", "\t": r"\011", "\n": r"\012", "\\": r"\134"}
)
# Each process whose parent chain reaches PID 1 and is not this reap's: a live exec's
# chain ends at PPid 0, so PID 1, harness commands and the reap itself survive.
_ORPHANS = r"""{ p = $1 + 0; up[p] = $2 + 0; if (p > top) top = p }
END { for (q = me; q > 1 && (q in up); q = up[q]) mine[q] = 1
  for (p = 2; p <= top; p++) {
    if (!(p in up) || (p in mine)) continue
    for (q = p; q > 1 && q != me && (q in up); q = up[q]) ;
    if (q == 1) print p } }"""
# PR #3941 review: parents come from status, which escapes a newline the role may put
# in its process name; a subshell per file confines a vanished file's redirect error.
_REAP = (
    "last=; while :; do t=$(for s in /proc/[0-9]*/status; do "
    "(while read -r k v; do case $k in Pid:) p=$v;; "
    'PPid:) echo "$p $v"; break;; esac; done < "$s") 2>/dev/null; done | '
    f"awk -v me=$$ {shlex.quote(_ORPHANS)}); "
    '[ -n "$t" ] && [ "$t" != "$last" ] || break; '
    "kill -KILL $t 2>/dev/null; last=$t; done"
)


class Role(BaseModel):
    """One ordered seat and the prompt, duration and paths it receives."""

    name: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    prompt: str
    writes: list[str]
    time_limit_sec: int = Field(gt=0, strict=True)
    hide: list[str] = Field(default_factory=list)
    fix_prompt: str | None = None


class Verdict(BaseModel):
    """The final role's result file and field."""

    file: str
    key: str = Field(min_length=1)
    pass_value: str = Field(alias="pass", min_length=1)


class Recovery(BaseModel):
    """Use an earlier, larger copy of an explicitly declared folder on exhaustion."""

    folder: str
    ratio: FiniteFloat = Field(gt=1)


class Plan(BaseModel):
    """The data-only role relay contract."""

    roles: list[Role] = Field(min_length=1)
    max_fix_rounds: int = Field(ge=0, strict=True)
    verdict: Verdict
    restore_if_shrunk: Recovery | None = None


def _validate_relative(path: str) -> None:
    """Reject paths that may escape a directory or be interpreted by Git."""
    parts = path.split("/")
    if any(
        part.lower() in {".", "..", ".git"} or not _PATH_PART.fullmatch(part)
        for part in parts
    ):
        raise ValueError(f"invalid role-relay path: {path!r}")


def _load_plan(root: Path, seats: list[str]) -> tuple[Plan, dict[str, str]]:
    """Read and validate the task's plan and its contained prompt files."""
    folder = (root / "team").resolve(strict=True)
    if not folder.is_relative_to(root):
        raise ValueError("role-relay team directory must be inside the task")

    def read_file(file: str) -> str:
        """Read a regular file confined to the role data directory."""
        _validate_relative(file)
        path = (folder / file).resolve(strict=True)
        if not path.is_relative_to(folder) or not path.is_file():
            raise ValueError(f"role-relay file must be inside team/: {file}")
        return path.read_text(encoding="utf-8")

    plan = Plan.model_validate_json(read_file("team.json"))
    roles = plan.roles
    if len(roles) != len(seats):
        raise ValueError(
            f"role-relay declares {len(roles)} roles "
            f"but the launch has {len(seats)} seats"
        )
    if len({role.name for role in roles}) != len(roles):
        raise ValueError("role-relay role names must be unique")
    folders: set[str] = set()
    prompts = {}
    for role in roles:
        for path in role.writes:
            _validate_relative(path)
            if any(
                path == p or path.startswith(p + "/") or p.startswith(path + "/")
                for p in folders
            ):
                raise ValueError(f"role-relay writable folder overlaps another: {path}")
            folders.add(path)
        for hidden in role.hide:
            if not hidden.startswith("/") or role.writes or role.fix_prompt:
                raise ValueError(
                    "role-relay hide requires an absolute path "
                    "and a read-only role that runs once"
                )
            _validate_relative(hidden[1:])
        prompts[role.prompt] = read_file(role.prompt)
        if role.fix_prompt is not None:
            prompts[role.fix_prompt] = read_file(role.fix_prompt)
    if (
        plan.max_fix_rounds
        and sum(role.fix_prompt is not None for role in roles[:-1]) != 1
    ):
        raise ValueError("role-relay fix rounds require one fixer before the checker")
    _validate_relative(plan.verdict.file)
    if not any(plan.verdict.file.startswith(path + "/") for path in roles[-1].writes):
        raise ValueError("role-relay verdict must be in a writable checker folder")
    recovery = plan.restore_if_shrunk
    if recovery is not None and (
        recovery.folder not in folders or "/" in recovery.folder
    ):
        raise ValueError(
            "role-relay recovery requires a declared top-level writable folder"
        )
    return plan, prompts


def _not_json(constant: str) -> NoReturn:
    """Refuse NaN and Infinity, which Python's parser accepts but JSON does not."""
    raise ValueError(f"not JSON: {constant}")


def _seat_git() -> str:
    """Isolate runner Git from the seat's settings on every turn."""
    # GE's ge-docker exposes the hub without extra headers. The harness's
    # credential store path is fixed by the runner, so no seat include is needed.
    helper = shlex.join(["store", f"--file={GIT_CREDENTIALS}"])
    return (
        "unset GIT_CONFIG GIT_CONFIG_PARAMETERS GIT_COMMON_DIR "
        "GIT_INDEX_FILE GIT_TEMPLATE_DIR; "
        "export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_COUNT=2 "
        "GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0='*' "
        f"GIT_CONFIG_KEY_1=credential.helper GIT_CONFIG_VALUE_1={shlex.quote(helper)}"
    )


def _fence_paths(*paths: str) -> str:
    """Pair each filesystem path with its spelling in Linux mountinfo."""
    return shlex.join(
        part for path in paths for part in (path, path.translate(_MOUNT_ESCAPES))
    )


def _fence() -> str:
    """Define `fence`, which refuses a clear via a symlink or over a protected path."""
    return (
        'clash() { case "$1/" in "$2"/*) ;; *) case "$2/" in "$1"/*) ;; '
        "*) return 1;; esac;; esac; "
        'echo "role-relay: refusing to clear $1, which overlaps $2" >&2; }; '
        'fence() { while [ "$#" -gt 0 ]; do p=$1; encoded=$2; shift 2; '
        'if [ -d "$p" ] || [ -L "$p" ]; then d=$p; '
        'elif [ -e "$p" ]; then d=${p%/*}; else continue; fi; d=${d:-/}; '
        'if [ -L "$p" ] || ! (cd -P "$d" && [ "$PWD" = "$d" ]); then '
        'echo "role-relay: refusing to clear $p through a symlink" >&2; return 1; fi; '
        f"for m in {shlex.join(_PROTECTED)}; do "
        'if clash "$p" "$m"; then return 1; fi; done; '
        'while read -r _ _ _ _ m _; do if clash "$encoded" "$m"; then return 1; fi; '
        f"done < {shlex.quote(_MOUNTS)}; done; }}"
    )


def _refresh_script(
    workdir: str, url: str, folders: list[str], hide: list[str], verdict: str | None
) -> str:
    """Give a seat current main without hidden paths, Git login or an old verdict."""
    d = shlex.quote(workdir)
    clone = clone_script(workdir, url)
    # PR #3941 review: peer prompts never reach a seat. The clone holds only main, which
    # the hub seeds from Harbor's environment/ upload; team/ stays on the runner
    # (_load_plan), and each launch sends only that role's own prompt (_text).
    cmd = (
        f"set -e; {_fence()}; mkdir -p {d}; fence {_fence_paths(workdir, *hide)}; "
        f"{_seat_git()}; export GIT_DIR={d}/.git GIT_WORK_TREE={d}; "
        f"find {d} -mindepth 1 -delete; ({clone}); cd {d}"
    )
    if folders:
        cmd += f"; mkdir -p -- {shlex.join(folders)}"
    if verdict:
        path = _fence_paths(posixpath.join(workdir, verdict))
        cmd += f"; fence {path}; rm -f -- {shlex.quote(verdict)}"
    if hide:
        cmd += (
            f"; fence {_fence_paths(*hide)}; for path in {shlex.join(hide)}; do "
            'if [ -f "$path" ]; then rm -f -- "$path"; '
            'elif [ -d "$path" ]; then find "$path" -mindepth 1 -delete; fi; done'
            f"; mkdir -p {d}; cd {d}; if [ -e .git ]; then find .git -delete; fi"
            f"; rm -f {shlex.quote(GIT_CREDENTIALS)}; git init -q"
        )
    return cmd


def _collect_script(workdir: str, url: str, folders: list[str], role: str) -> str:
    """Commit declared folders from disk with a fresh index and no role Git config."""
    owned = shlex.join(folders)
    remote = shlex.quote(url)
    return (
        f"set -e; cd {shlex.quote(workdir)}; new=$(mktemp -d); "
        """trap 'find "$new" -delete' EXIT; export GIT_DIR=$new GIT_WORK_TREE=$PWD; """
        f"{_seat_git()}; git init -q; "
        f"git fetch -q {remote} main; main=$(git rev-parse FETCH_HEAD); "
        f'git read-tree "$main"; git rm -rfq --cached --ignore-unmatch -- {owned}; '
        f'for d in {owned}; do [ -d "$d" ] || continue; '
        'find "./$d" -name .git -prune -exec rm -rf {} +; '
        'git add -Af -- "$d"; done; '
        "t=$(git write-tree); "
        'if [ "$t" != "$(git rev-parse "$main^{tree}")" ]; then '
        f'c=$(git {_COMMIT_AS} commit-tree "$t" -p "$main" -m {shlex.quote(role)}); '
        f'git push -q {remote} "$c:refs/heads/main"; fi'
    )


def _boundary_script(text: str) -> str:
    """Commit on main from the hub, so every push admitted before it is refused."""
    message = shlex.quote(text)
    return (
        f"set -e; while :; do m=$({_HUB_GIT} rev-parse main); "
        f'c=$({_HUB_GIT} {_COMMIT_AS} commit-tree "$m^{{tree}}" -p "$m" -m {message}); '
        f'{_HUB_GIT} update-ref refs/heads/main "$c" "$m" && break; '
        f'[ "$({_HUB_GIT} rev-parse main)" != "$m" ] || exit 1; done'
    )


def _recovery_script(guard: Recovery, snapshots: list[str]) -> str:
    """Restore the largest saved folder when it exceeds the declared shrink ratio."""
    folder = shlex.quote(guard.folder)
    size = (
        f'{_HUB_GIT} ls-tree -rl "$1" -- {folder}/'
        f" | awk '!/{_CACHE_DIRS}/ {{s+=$4}} END {{print s+0}}'"
    )
    return (
        f"set -e; size() {{ {size}; }}; now=$(size main); best=; top=$now; "
        f'for s in {shlex.join(snapshots)}; do n=$(size "$s"); '
        """if [ "$n" -gt "$top" ]; then best=$s; top=$n; fi; done; """
        'if [ -n "$best" ] && '
        f'awk "BEGIN {{exit !($top > $now * {guard.ratio})}}"; then '
        f"t=$({{ {_HUB_GIT} ls-tree main | awk -F'\\t' -v d={folder} '$2 != d'; "
        f'{_HUB_GIT} ls-tree "$best" -- {folder}; }} | {_HUB_GIT} mktree); '
        f'c=$({_HUB_GIT} {_COMMIT_AS} commit-tree "$t" -p main '
        "-m 'restore role folder'); "
        f'{_HUB_GIT} update-ref refs/heads/main "$c"; echo "$best"; fi'
    )


@dataclass
class Phase:
    """The active role's start time and whether it belongs to a fix round."""

    role: Role
    started_at: float
    fix: bool


class RoleRelay(Orchestration):
    """Launch roles and bounded fixes from the task's data and the hub result."""

    name = ROLE_RELAY_STRATEGY
    cli_subagents = False

    def __init__(self) -> None:
        """Initialize per-trial relay state."""
        self.phase: Phase
        self.finished: list[dict[str, Any]] = []
        self.snapshots: list[str] = []
        self.restored: str | None = None
        self.reason: str | None = None

    def roles(self, agents: list[str]) -> dict[str, str]:
        """Register all seats on the board as peers."""
        return dict.fromkeys(agents, PEER)

    async def start(self, team: TeamAgent) -> None:
        """Load the task data and install the policy before a role can run."""
        # Review note: Harbor's agent environment_dir is always <task>/environment
        # (TaskPaths); steps get no environment/ of their own, so this is the task root.
        root = Path(team._env.environment_dir).parent.resolve()
        self.plan, self.prompts = _load_plan(root, team.agents)
        self.seats = dict(
            zip((role.name for role in self.plan.roles), team.agents, strict=True)
        )
        self.folders = [folder for role in self.plan.roles for folder in role.writes]
        await self._install_policy(team)
        await self._prepare(team, self.plan.roles[0])

    def prompt(self, team: TeamAgent, name: str, instruction: str) -> str | None:
        """Start only the first role with its own prompt."""
        first = self.plan.roles[0]
        if name != self.seats[first.name]:
            return None
        self.phase = Phase(first, time.monotonic(), False)
        return self._text(team, first.prompt)

    async def tick(self, team: TeamAgent) -> None:
        """Collect a finished role and launch the next one, or apply the verdict."""
        role, start, fix = self.phase.role, self.phase.started_at, self.phase.fix
        seat = self.seats[role.name]
        timed_out = seat in team.running
        if timed_out:
            if time.monotonic() - start < role.time_limit_sec:
                return
            await team.stop(seat)
        # PR #3941 review: end what the role left running before collecting its folders;
        # the harness runs its checkpoint jobs in seats only under this lock.
        async with team._ckpt_lock:
            await self._seat(team, role, _REAP, _admin(team._env))
        if role.writes:
            # PR #3941 review: git checks a push's old main as it lands, so this commit
            # refuses each push the role sent before the reap: none lands mid-collect.
            await self._hub(team, _boundary_script(f"reaped {role.name}"))
            await self._seat(
                team,
                role,
                _collect_script(
                    team.workdir,
                    team._env.team_git_url,
                    role.writes,
                    role.name,
                ),
            )
            await self._authorize(team, None)
            # Likewise for any push the role's policy admitted during the collect.
            await self._hub(team, _boundary_script(f"end of {role.name}"))
        result = {
            "role": role.name,
            "fix": fix,
            "timed_out": timed_out,
            "seconds": round(time.monotonic() - start, 1),
            "exit": team.runs.get(seat, {}).get("exit"),
        }
        self.finished.append(result)
        roles = self.plan.roles
        checker = roles[-1]
        if role is not checker:
            following = checker if fix else roles[roles.index(role) + 1]
            await self._launch(team, following, following.prompt, fix)
            return
        verdict = await self._verdict(team)
        result["verdict"] = verdict if verdict is not None else "missing"
        if verdict == self.plan.verdict.pass_value:
            self.reason = "verdict_pass"
        elif len(self.snapshots) < self.plan.max_fix_rounds:
            fixer = next(role for role in roles[:-1] if role.fix_prompt is not None)
            assert fixer.fix_prompt is not None
            self.snapshots.append(
                (await self._hub(team, f"{_HUB_GIT} rev-parse main")).strip()
            )
            await self._launch(team, fixer, fixer.fix_prompt, True)
        else:
            guard = self.plan.restore_if_shrunk
            if guard is not None and self.snapshots:
                self.restored = (
                    await self._hub(team, _recovery_script(guard, self.snapshots))
                ).strip() or None
            self.reason = "fix_rounds_used"

    def end_reason(self, team: TeamAgent) -> str | None:
        """Stop supervision after the checker passes or fixes are exhausted."""
        return self.reason

    def record(self, team: TeamAgent) -> dict[str, Any]:
        """Record phase metadata for the trial."""
        return {
            "metadata": {
                "role_relay": {"phases": self.finished, "restored_from": self.restored}
            }
        }

    def _text(self, team: TeamAgent, file: str) -> str:
        """Substitute board identities into just the selected prompt."""
        text = self.prompts[file]
        for role, seat in self.seats.items():
            text = text.replace(f"@@{role}@@", team.facing(seat))
        return text

    async def _launch(self, team: TeamAgent, role: Role, file: str, fix: bool) -> None:
        """Prepare the selected role and start a fresh CLI session."""
        await self._prepare(team, role)
        self.phase = Phase(role, time.monotonic(), fix)
        team.launch(self.seats[role.name], self._text(team, file))

    async def _prepare(self, team: TeamAgent, role: Role) -> None:
        """Refresh only the sandbox about to run."""
        checker = role is self.plan.roles[-1]
        script = _refresh_script(
            team.workdir,
            team._env.team_git_url,
            self.folders,
            role.hide,
            self.plan.verdict.file if checker else None,
        )
        await self._seat(team, role, script)
        await self._authorize(team, role)

    async def _authorize(self, team: TeamAgent, role: Role | None) -> None:
        """Let only the active role push its folders; None lets no identity push."""
        prefixes: dict[str, list[str]] = {}
        if role is not None:
            prefixes[team.facing(self.seats[role.name])] = [
                path + "/" for path in role.writes
            ]
        await team._env.hub.upload_bytes(json.dumps(prefixes).encode(), _POLICY)

    async def _install_policy(self, team: TeamAgent) -> None:
        """Install GE's hook beside the upstream hook on this trial's hub."""
        git_hooks = f"{TEAM_GIT}/hooks"
        script = f"{git_hooks}/role-relay.py"
        upstream = f"{git_hooks}/pre-receive-upstream"
        hook = f"{git_hooks}/pre-receive"
        await team._env.hub.upload_bytes(
            Path(__file__).with_name("role_relay_git_hook.py").read_bytes(), script
        )
        entrypoint = shlex.quote(
            f"#!/bin/sh\nexec {VENV_BIN}/python {script} {_POLICY} {upstream}\n"
        )
        await self._hub(
            team,
            (
                f"set -e; [ -e {upstream} ] || cp -p {hook} {upstream}; "
                f"printf %s {entrypoint} > {hook}.next; "
                f"chmod 755 {hook}.next; mv {hook}.next {hook}"
            ),
        )

    async def _verdict(self, team: TeamAgent) -> str | None:
        """Read the checker's verdict: a JSON string, or true/false spelled as JSON."""
        want = self.plan.verdict
        ref = shlex.quote(f"main:{want.file}")
        raw = await self._hub(team, f"{_HUB_GIT} show {ref} 2>/dev/null || true")
        try:
            verdict = json.loads(
                raw, parse_constant=_not_json, parse_float=Decimal, parse_int=Decimal
            )
        except (ValueError, RecursionError, ArithmeticError):
            return None
        value = verdict.get(want.key) if isinstance(verdict, dict) else None
        if isinstance(value, bool):
            return json.dumps(value)
        return value if isinstance(value, str) else None

    async def _hub(self, team: TeamAgent, command: str) -> str:
        """Execute a strategy command on the trusted trial hub."""
        # Review note: this and _seat's one-shot deadline are waits under Code rule 11,
        # not rule 12 caps, and match the harness's own per-command deadlines.
        result = await team._env.exec(command, user="root", timeout_sec=120)
        if result.return_code:
            raise RuntimeError(f"role-relay hub command failed ({result.return_code})")
        return result.stdout or ""

    async def _seat(
        self, team: TeamAgent, role: Role, command: str, user: str | None = None
    ) -> None:
        """Execute a workspace operation inside the selected role's sandbox."""
        result = await team._env.service_exec(
            command, service=self.seats[role.name], timeout_sec=300, user=user
        )
        if result.return_code:
            raise RuntimeError(
                f"role-relay sync for {role.name} failed ({result.return_code})"
            )
