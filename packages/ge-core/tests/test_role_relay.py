"""Tests for bundled sequential team orchestration."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

# Deep enough that json.loads raises RecursionError rather than ValueError.
_DEEP = "[" * 200000 + "]" * 200000


def _git(repo: Path, *args: str) -> str:
    """Run Git against a disposable repository."""
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


@pytest.mark.parametrize(
    ("role", "file", "ref", "allowed", "revert"),
    [
        ("executor", "workspace/approved.txt", "main", True, False),
        ("checker", "submission/verdict.json", "main", True, False),
        ("planner", "unowned.txt", "main", False, False),
        ("executor", "unowned.txt", "main", False, False),
        ("executor", "unowned.txt", "main", False, True),
        ("executor", "workspace-x/sibling.txt", "main", False, False),
        ("checker", "workspace/blocked.txt", "main", False, False),
        ("checker", "submission/verdict.json", "checker/draft", False, False),
        ("unknown", "workspace/blocked.txt", "main", False, False),
    ],
)
def test_hook_limits_team_pushes(
    tmp_path: Path, role: str, file: str, ref: str, allowed: bool, revert: bool
) -> None:
    """The real receive hook applies role ownership to the published tree and refs."""
    from ge_core.harbor import role_relay_git_hook

    bare = tmp_path / "team.git"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(bare))
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.name", "Role relay")
    _git(work, "config", "user.email", "role-relay@example.invalid")
    _git(work, "commit", "--allow-empty", "-m", "base")
    _git(work, "push", "origin", "main")
    old = _git(bare, "rev-parse", "main")
    policy = bare / "role-prefixes.json"
    policy.write_text(
        json.dumps(
            {"planner": [], "executor": ["workspace/"], "checker": ["submission/"]}
        )
    )
    upstream = bare / "hooks" / "pre-receive-upstream"
    upstream.write_text("#!/bin/sh\ncat >/dev/null\n")
    upstream.chmod(0o755)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{role_relay_git_hook.__file__}" '
        f'"{policy}" "{upstream}"\n'
    )
    hook.chmod(0o755)
    target = work / file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("value\n")
    _git(work, "add", "--", file)
    _git(work, "commit", "-m", "update")
    if revert:
        _git(work, "revert", "--no-edit", "HEAD")
    # Review note: fast-forward-only is the harness hub's own denyNonFastForwards
    # (hubruntime.py), which Git enforces whatever this hook says; this covers paths.
    result = subprocess.run(
        ["git", "-C", str(work), "push", "origin", f"HEAD:refs/heads/{ref}"],
        env={**os.environ, "REMOTE_USER": role},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is allowed, result.stderr
    assert (_git(bare, "rev-parse", "main") != old) is allowed
    assert _git(bare, "for-each-ref", "--format=%(refname)") == "refs/heads/main"


@pytest.fixture
def role_relay(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load the strategy against the small surface of the optional harness."""
    from ge_core.harbor import team_environment

    package = "multi_agent_harness.harbor"
    modules: dict[str, dict[str, object]] = {
        "agent": {
            "CLAUDE_MANAGED_DIR": "/etc/claude-code",
            "GIT_CREDENTIALS": "/credentials",
            "GIT_INCLUDE": "/run/secrets/gitconfig",
            "HANDOFF": "/run/handoff",
            "LOGS": "/logs/agent",
            "SECRETS": "/run/secrets",
            "_admin": Mock(return_value="root"),
            "clone_script": Mock(return_value="clone"),
        },
        "hubruntime": {"TEAM_GIT": "/srv/git/team.git", "VENV_BIN": "/opt/harness/bin"},
        "orchestration": {"PEER": "peer", "Orchestration": object},
    }
    for name, attributes in modules.items():
        fake = ModuleType(f"{package}.{name}")
        vars(fake).update(attributes)
        monkeypatch.setitem(sys.modules, fake.__name__, fake)
    source = Path(team_environment.__file__).with_name("role_relay.py")
    spec = importlib.util.spec_from_file_location("test_role_relay_strategy", source)
    assert spec and spec.loader
    strategy = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, strategy)
    spec.loader.exec_module(strategy)
    return strategy


@pytest.mark.parametrize(
    ("first_verdict", "first_result"),
    [
        ('{"verdict":"fail"}', "fail"),
        ('{"checks":[{"verdict":"pass"}],"verdict":"fail",', "missing"),
        ('{"verdict":' + _DEEP + "}", "missing"),
    ],
)
@pytest.mark.parametrize("planner_times_out", [False, True])
async def test_relay_isolates_prompts_and_retries(
    role_relay: ModuleType,
    tmp_path: Path,
    planner_times_out: bool,
    first_verdict: str,
    first_result: str,
) -> None:
    """Start roles sequentially and stop after the checker passes a targeted fix."""
    folder = tmp_path / "team"
    folder.mkdir()
    data = {
        "roles": [
            {
                "name": "plan",
                "prompt": "plan.md",
                "time_limit_sec": 5,
                "writes": [],
                "hide": ["/team"],
            },
            {
                "name": "build",
                "prompt": "build.md",
                "fix_prompt": "fix.md",
                "time_limit_sec": 5,
                "writes": ["workspace"],
            },
            {
                "name": "judge",
                "prompt": "judge.md",
                "time_limit_sec": 5,
                "writes": ["submission"],
            },
        ],
        "verdict": {"file": "submission/result.json", "key": "verdict", "pass": "pass"},
        "max_fix_rounds": 2,
    }
    (folder / "team.json").write_text(json.dumps(data))
    for file, prompt in {
        "plan.md": "Full spec",
        "build.md": "Implement the brief. Contact @@judge@@.",
        "fix.md": "Use feedback from @@judge@@.",
        "judge.md": "Check the full spec",
    }.items():
        (folder / file).write_text(prompt)
    ok = SimpleNamespace(return_code=0, stdout="")
    events: list[tuple[str, object]] = []
    verdicts = iter([first_verdict, '{"verdict":"pass"}'])

    def seat_exec(command: str, *, service: str, **kwargs: object) -> object:
        """Record which kind of seat command ran where."""
        kind = "collect" if "commit-tree" in command else "refresh"
        if command == role_relay._REAP:
            locked = " locked" if team._ckpt_lock.locked() else ""
            kind = f"reap as {kwargs.get('user')}{locked}"
        events.append((kind, service))
        return ok

    def hub_exec(command: str, **kwargs: object) -> object:
        """Answer hub commands, recording each boundary commit on main."""
        if "update-ref" in command:
            events.append(("boundary", "reaped" if "reaped " in command else "end"))
        elif " show " in command:
            return SimpleNamespace(return_code=0, stdout=next(verdicts))
        elif command.endswith("rev-parse main"):
            return SimpleNamespace(return_code=0, stdout="saved")
        return ok

    def upload(data: bytes, path: str) -> None:
        """Record each push policy the runner writes."""
        if path.endswith("role-prefixes.json"):
            events.append(("policy", json.loads(data)))

    env = SimpleNamespace(
        environment_dir=tmp_path / "environment",
        team_git_url="http://hub/git/team.git",
        hub=SimpleNamespace(upload_bytes=AsyncMock(side_effect=upload)),
        service_exec=AsyncMock(side_effect=seat_exec),
        exec=AsyncMock(side_effect=hub_exec),
    )
    team = SimpleNamespace(
        _env=env,
        workdir="/team",
        agents=["one", "two", "three"],
        facing=str.upper,
        launch=Mock(),
        running=set(),
        runs={},
        stop=AsyncMock(side_effect=lambda seat: events.append(("stop", seat))),
        _ckpt_lock=asyncio.Lock(),
    )
    relay = role_relay.RoleRelay()
    await relay.start(team)
    assert relay.prompt(team, "one", "Generic instruction") == "Full spec"
    assert relay.prompt(team, "two", "Generic instruction") is None
    if planner_times_out:
        team.running.add("one")
        await relay.tick(team)
        team.launch.assert_not_called()
        relay.phase.started_at -= 5
    await relay.tick(team)
    if planner_times_out:
        team.stop.assert_awaited_once_with("one")
        team.running.clear()
    else:
        team.stop.assert_not_awaited()
    for _ in range(4):
        await relay.tick(team)
    assert [call.args for call in team.launch.call_args_list] == [
        ("two", "Implement the brief. Contact THREE."),
        ("three", "Check the full spec"),
        ("two", "Use feedback from THREE."),
        ("three", "Check the full spec"),
    ]
    assert relay.end_reason(team) == "verdict_pass"
    reaped = [("reap as root locked", "one")]
    if planner_times_out:
        reaped.insert(0, ("stop", "one"))
    rounds: list[tuple[str, object]] = []
    for seat, prefix in (("two", "workspace/"), ("three", "submission/")):
        rounds += [("refresh", seat), ("policy", {seat.upper(): [prefix]})]
        rounds += [("reap as root locked", seat), ("boundary", "reaped")]
        rounds += [("collect", seat), ("policy", {}), ("boundary", "end")]
    first = [("refresh", "one"), ("policy", {"ONE": []})]
    assert events == [*first, *reaped, *rounds, *rounds]
    refreshes = {
        call.kwargs["service"]: call.args[0]
        for call in env.service_exec.call_args_list
        if "fence " in call.args[0]
    }
    assert "rm -f -- submission/result.json" in refreshes["three"]
    assert "submission/result.json" not in refreshes["two"]
    assert [
        json.loads(call.args[0])
        for call in env.hub.upload_bytes.call_args_list
        if call.args[1].endswith("role-prefixes.json")
    ] == [
        {"ONE": []},
        {"TWO": ["workspace/"]},
        {},
        {"THREE": ["submission/"]},
        {},
        {"TWO": ["workspace/"]},
        {},
        {"THREE": ["submission/"]},
        {},
    ]
    assert [phase["verdict"] for phase in relay.finished if "verdict" in phase] == [
        first_result,
        "pass",
    ]
    assert relay.finished[0]["timed_out"] is planner_times_out
    assert [phase["fix"] for phase in relay.finished] == [
        False,
        False,
        False,
        True,
        True,
    ]


def test_relay_rejects_a_plan_link_outside_team(
    role_relay: ModuleType, tmp_path: Path
) -> None:
    """The runner confines its plan reads to the task's team directory."""
    folder = tmp_path / "team"
    folder.mkdir()
    other = tmp_path / "other.json"
    other.write_text("{}")
    (folder / "team.json").symlink_to(other)
    with pytest.raises(ValueError, match="file must be inside team"):
        role_relay._load_plan(tmp_path, ["one"])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"passed":true}', "true"),
        ('{"passed":"pass"}', "pass"),
        ('{"passed":"pass",', None),
        ('{"passed":true,', None),
        ('{"checks":[{"passed":true}],"passed":false,', None),
        ('{"checks":[{"passed":true}],"passed":false}', "false"),
        ('{"checks":[{"passed":false}],"passed":true}', "true"),
        ('{"passed":truex', None),
        ('{"passed":true,"score":NaN}', None),
        ('{"passed":Infinity}', None),
        ('{"passed":1e999}', None),
        ('{"passed":true,"score":-1e999}', "true"),
        ('{"passed":1' + "0" * 308 + "}", None),
        ('{"passed":1e-9999}', None),
        ('{"passed":1}', None),
        ('{"passed":0.5}', None),
        ('{"passed":null}', None),
        ('{"passed":true,"n":1' + "0" * 5000 + "}", "true"),
        ('{"passed":true,"deep":' + _DEEP + "}", None),
        ('{"passed":true,"score":1e9999999999999999999}', None),
        ('{"passed":1e9999999999999999999}', None),
        ('{"other":true}', None),
    ],
)
async def test_checker_normalizes_json_verdict(
    role_relay: ModuleType, raw: str, expected: str | None
) -> None:
    """Only a JSON string or true/false counts; true/false use their JSON spelling."""
    relay = role_relay.RoleRelay()
    relay.plan = SimpleNamespace(
        verdict=role_relay.Verdict.model_validate(
            {"file": "submission/answer.json", "key": "passed", "pass": "true"}
        )
    )
    team = SimpleNamespace(
        _env=SimpleNamespace(
            exec=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout=raw))
        )
    )
    assert await relay._verdict(team) == expected


@pytest.mark.parametrize(
    ("current", "cache", "restored"),
    [
        pytest.param("x\n", False, True, id="shrunk"),
        pytest.param("saved version of the projec\n", False, False, id="within-ratio"),
        pytest.param("saved version of the project\n", True, False, id="cache-only"),
    ],
)
def test_shrink_recovery_keeps_sibling_paths(
    role_relay: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    current: str,
    cache: bool,
    restored: bool,
) -> None:
    """Restore only a folder that shrank past the ratio, keeping the attestation."""
    _git(tmp_path, "init", "--initial-branch=main")
    _git(tmp_path, "config", "user.name", "Role relay")
    _git(tmp_path, "config", "user.email", "role-relay@example.invalid")
    work = tmp_path / "workspace"
    submission = tmp_path / "submission"
    work.mkdir()
    submission.mkdir()
    (work / "project.txt").write_text("saved version of the project\n")
    if cache:
        (work / "node_modules").mkdir()
        (work / "node_modules" / "big.js").write_text("x" * 1000)
    (submission / "result.json").write_text("initial\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "snapshot")
    saved = _git(tmp_path, "rev-parse", "main")
    (work / "project.txt").write_text(current)
    if cache:
        _git(tmp_path, "rm", "-rq", "workspace/node_modules")
    (submission / "result.json").write_text("current\n")
    _git(tmp_path, "commit", "-am", "fix")
    monkeypatch.setattr(role_relay, "_HUB_GIT", f"git -C {shlex.quote(str(tmp_path))}")
    guard = role_relay.Recovery(folder="workspace", ratio=1.1)
    result = subprocess.check_output(
        ["sh", "-c", role_relay._recovery_script(guard, [saved])], text=True
    )
    assert result.strip() == (saved if restored else "")
    assert _git(tmp_path, "show", "main:workspace/project.txt") == (
        "saved version of the project" if restored else current.strip()
    )
    assert _git(tmp_path, "show", "main:submission/result.json") == "current"


def _refresh(
    role_relay: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    hide: list[str],
    mounts: list[Path | str],
    clone: str = "true",
    verdict: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a seat refresh on disposable directories with modeled mount metadata."""
    table = root / "mountinfo"
    table.write_text(
        "".join(
            f"{n} 1 8:1 / {m} rw - ext4 /dev/sda1 rw\n"
            for n, m in enumerate(["/", *mounts], 20)
        )
    )
    monkeypatch.setattr(role_relay, "_MOUNTS", str(table), raising=False)
    protected = (str(root / "run" / "harness"),)
    monkeypatch.setattr(role_relay, "_PROTECTED", protected, raising=False)
    monkeypatch.setattr(role_relay, "GIT_CREDENTIALS", str(root / "credentials"))
    monkeypatch.setattr(role_relay, "clone_script", lambda workdir, url: clone)
    script = role_relay._refresh_script(str(root / "team"), "unused", [], hide, verdict)
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True)


@pytest.mark.parametrize(
    ("hide", "mount", "link", "kept"),
    [
        pytest.param([], "team/vol", None, "team/vol/data", id="mount-below-workdir"),
        pytest.param(
            ["opt/datasets"],
            "opt/datasets/vol",
            None,
            "opt/datasets/vol/data",
            id="mount-below-hide",
        ),
        pytest.param(
            ["run/mnt/sub"], "run/mnt", None, "run/mnt/sub/data", id="hide-in-mount"
        ),
        pytest.param(["run"], None, None, "run/harness/data", id="harness-path"),
        pytest.param(["link/sub"], None, "link", "elsewhere/sub/data", id="symlink"),
        pytest.param(
            ["team/ws/sub"], None, "team/ws", "elsewhere/sub/data", id="cloned-symlink"
        ),
    ],
)
def test_refresh_refuses_unsafe_clears(
    role_relay: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hide: list[str],
    mount: str | None,
    link: str | None,
    kept: str,
) -> None:
    """No clear reaches a mount, a harness path or a symlink target."""
    root = tmp_path.resolve()
    for file in ("team/keep.txt", kept):
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        (root / file).write_text("kept\n")
    clone = "true"
    if link == "team/ws":
        clone = f"ln -s {root / 'elsewhere'} {root / link}"
    elif link:
        (root / link).symlink_to(root / "elsewhere")
    result = _refresh(
        role_relay,
        monkeypatch,
        root,
        [str(root / path) for path in hide],
        [root / mount] if mount else [],
        clone,
    )
    assert result.returncode != 0
    assert "role-relay: refusing" in result.stderr
    assert (root / kept).read_text() == "kept\n"
    if link != "team/ws":
        assert (root / "team" / "keep.txt").is_file()


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("my work", r"my\040work"),
        ("a\tb", r"a\011b"),
        ("a\nb", r"a\012b"),
        (r"a\b", r"a\134b"),
    ],
)
@pytest.mark.parametrize("suffix", ["", "/team", "/team/vol", "/team-other"])
def test_refresh_compares_escaped_mount_paths(
    role_relay: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str,
    encoded: str,
    suffix: str,
) -> None:
    """Mountinfo escapes must protect the workspace without matching its siblings."""
    parent = tmp_path.resolve()
    root = parent / name
    sentinel = root / "team/vol/keep"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("kept")
    result = _refresh(
        role_relay, monkeypatch, root, [], [f"{parent}/{encoded}{suffix}"]
    )
    if suffix == "/team-other":
        assert result.returncode == 0, result.stderr
        assert not sentinel.exists()
    else:
        assert result.returncode != 0
        assert "overlaps" in result.stderr
        assert sentinel.read_text() == "kept"


@pytest.mark.parametrize("link", ["team", "opt/datasets"])
def test_refresh_refuses_a_symlinked_path(
    role_relay: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, link: str
) -> None:
    """A workdir or hide path that is a symlink is refused, and its target is kept."""
    root = tmp_path.resolve()
    (root / "elsewhere").mkdir()
    (root / "elsewhere" / "data").write_text("kept\n")
    (root / link).parent.mkdir(parents=True, exist_ok=True)
    (root / link).symlink_to(root / "elsewhere")
    clone = f"echo main > {root / 'team' / 'main.txt'}"
    hide = [str(root / "opt" / "datasets")]
    result = _refresh(role_relay, monkeypatch, root, hide, [], clone)
    assert result.returncode != 0
    assert "through a symlink" in result.stderr
    assert [path.name for path in (root / "elsewhere").iterdir()] == ["data"]
    assert (root / link).is_symlink()


@pytest.mark.parametrize("hidden", [False, True])
def test_refresh_ignores_previous_turn_git_config(
    role_relay: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hidden: bool,
) -> None:
    """Seat settings must affect neither the new checkout nor the hidden seat's init."""
    root = tmp_path.resolve()
    seed, team = root / "seed", root / "team"
    _git(root, "init", "--initial-branch=main", str(seed))
    (seed / "notes.txt").write_bytes(b"notes\n")
    (seed / "verdict.json").write_text("{}")
    _git(seed, "-c", "core.autocrlf=false", "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "seed")
    clone = (
        f"cd {shlex.quote(str(team))} && git init -q"
        f" && git fetch -q {shlex.quote(str(seed))} main"
        " && git checkout -q -f -B main FETCH_HEAD"
    )
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    template = root / "template"
    template.mkdir()
    (template / "previous-seat").touch()
    (root / ".gitconfig").write_text(
        f'[core]\n autocrlf = true\n[init]\n templateDir = "{template}"\n'
    )
    hide = [str(root / "absent")] if hidden else []
    result = _refresh(
        role_relay,
        monkeypatch,
        root,
        hide,
        [],
        clone,
        None if hidden else "verdict.json",
    )
    assert result.returncode == 0, result.stderr
    if not hidden:
        assert not (team / "verdict.json").exists()
        assert (team / "notes.txt").read_bytes() == b"notes\n"
    assert not (team / ".git/previous-seat").exists()


@pytest.mark.parametrize("writes", [False, True])
def test_checker_counts_only_its_own_verdict(
    role_relay: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    writes: bool,
) -> None:
    """A verdict already in main is dropped unless this checker run writes one."""
    root = tmp_path.resolve()
    bare, seed, team = root / "team.git", root / "seed", root / "team"
    _git(root, "init", "--bare", "--initial-branch=main", str(bare))
    _git(root, "init", "--initial-branch=main", str(seed))
    verdict = "submission/result.json"
    for file in (verdict, "submission/notes.txt"):
        (seed / file).parent.mkdir(parents=True, exist_ok=True)
        (seed / file).write_text('{"verdict":"pass"}\n')
    _git(seed, "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "seed")
    _git(seed, "push", str(bare), "main")
    clone = (
        f"cd {team} && git init -q && git fetch -q {bare} main"
        " && git checkout -q -f -B main FETCH_HEAD"
    )
    result = _refresh(role_relay, monkeypatch, root, [], [], clone, verdict)
    assert result.returncode == 0, result.stderr
    assert not (team / verdict).exists()
    assert (team / "submission" / "notes.txt").is_file()
    if writes:
        (team / verdict).write_text('{"verdict":"pass"}\n')
    collect = role_relay._collect_script(str(team), str(bare), ["submission"], "judge")
    subprocess.run(["sh", "-c", collect], check=True, capture_output=True)
    shown = subprocess.run(
        ["git", "--git-dir", str(bare), "show", f"main:{verdict}"], capture_output=True
    )
    assert (shown.returncode == 0) is writes


@pytest.mark.parametrize(
    "kind",
    [
        "regular",
        pytest.param(
            "fifo",
            marks=pytest.mark.skipif(
                not hasattr(os, "mkfifo"), reason="requires FIFOs"
            ),
        ),
        pytest.param(
            "socket",
            marks=pytest.mark.skipif(
                not hasattr(socket, "AF_UNIX"), reason="requires Unix sockets"
            ),
        ),
    ],
)
def test_refresh_refuses_a_symlinked_verdict_parent(
    role_relay: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    """A verdict reached through a symlink in main is refused; its target is kept."""
    root = tmp_path.resolve()
    bare, seed, team = root / "team.git", root / "seed", root / "team"
    (root / "elsewhere").mkdir()
    target = root / "elsewhere" / "result.json"
    if kind == "fifo":
        os.mkfifo(target)
    elif kind == "socket":
        # Bind a short relative name even under a long pytest temp path.
        monkeypatch.chdir(target.parent)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(target.name)
    else:
        target.write_text("kept\n")
    _git(root, "init", "--bare", "--initial-branch=main", str(bare))
    _git(root, "init", "--initial-branch=main", str(seed))
    (seed / "submission").mkdir()
    (seed / "submission" / "out").symlink_to(root / "elsewhere")
    _git(seed, "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "seed")
    _git(seed, "push", str(bare), "main")
    clone = (
        f"cd {team} && git init -q && git fetch -q {bare} main"
        " && git checkout -q -f -B main FETCH_HEAD"
    )
    verdict = "submission/out/result.json"
    result = _refresh(
        role_relay, monkeypatch, root, [], [target.parent], clone, verdict
    )
    assert result.returncode != 0
    assert "through a symlink" in result.stderr
    if kind == "regular":
        assert target.read_text() == "kept\n"
    elif kind == "fifo":
        assert target.is_fifo()
    else:
        assert target.is_socket()


def test_boundary_refuses_a_push_admitted_before_it(
    role_relay: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A push held in the real hook while the runner commits the boundary is refused."""
    from ge_core.harbor import role_relay_git_hook

    root = tmp_path.resolve()
    bare, work, go = root / "team.git", root / "work", root / "go"
    _git(root, "init", "--bare", "--initial-branch=main", str(bare))
    _git(root, "clone", str(bare), str(work))
    commit = ["-c", "user.name=t", "-c", "user.email=t@t", "commit"]
    _git(work, *commit, "--allow-empty", "-m", "base")
    _git(work, "push", "origin", "main")
    base = _git(bare, "rev-parse", "main")
    policy = bare / "role-prefixes.json"
    policy.write_text(json.dumps({"build": ["workspace/"]}))
    os.mkfifo(go)
    upstream = bare / "hooks" / "pre-receive-upstream"
    upstream.write_text(f"#!/bin/sh\ncat >/dev/null\necho held >&2\nread x < {go}\n")
    upstream.chmod(0o755)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{role_relay_git_hook.__file__}" '
        f'"{policy}" "{upstream}"\n'
    )
    hook.chmod(0o755)
    (work / "workspace").mkdir()
    (work / "workspace" / "late.txt").write_text("late\n")
    _git(work, "add", "-A")
    _git(work, *commit, "-m", "late")
    push = subprocess.Popen(
        ["git", "-C", str(work), "push", "origin", "main"],
        env={**os.environ, "REMOTE_USER": "build"},
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert push.stderr
        line = ""
        while "held" not in line:
            line = push.stderr.readline()
            assert line, "the push ended before the hook held it"
        monkeypatch.setattr(role_relay, "_HUB_GIT", f"git --git-dir={bare}")
        subprocess.run(["sh", "-c", role_relay._boundary_script("build")], check=True)
        go.write_text("go\n")
        assert push.wait() != 0
        assert "incorrect old value" in push.stderr.read()
    finally:
        if push.poll() is None:
            push.kill()
            push.wait()
    assert _git(bare, "rev-parse", "main^") == base
    assert _git(bare, "ls-tree", "main") == ""


async def test_collect_survives_a_push_its_role_sent_earlier(
    role_relay: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A push the role sent before the reap, let on mid-collect, is refused at main."""
    from ge_core.harbor import role_relay_git_hook

    root = tmp_path.resolve()
    bare, work, seat, folder = (root / n for n in ("team.git", "work", "seat", "team"))
    _git(root, "init", "--bare", "--initial-branch=main", str(bare))
    _git(root, "clone", str(bare), str(work))
    commit = ["-c", "user.name=t", "-c", "user.email=t@t", "commit"]
    _git(work, *commit, "--allow-empty", "-m", "base")
    _git(work, "push", "origin", "main")
    policy = bare / "role-prefixes.json"
    policy.write_text(json.dumps({"build": ["workspace/"]}))
    for name in ("held1", "go1", "held2", "go2"):
        os.mkfifo(root / name)
    upstream = bare / "hooks" / "pre-receive-upstream"
    # The first two receives each wait in the hook until the test lets them on.
    upstream.write_text(
        f"#!/bin/sh\ncat >/dev/null\nfor n in 1 2; do mkdir {root}/seen$n 2>/dev/null "
        f"|| continue; echo held > {root}/held$n; read x < {root}/go$n; exit; done\n"
    )
    upstream.chmod(0o755)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{role_relay_git_hook.__file__}" '
        f'"{policy}" "{upstream}"\n'
    )
    hook.chmod(0o755)
    (work / "workspace").mkdir()
    (work / "workspace" / "late.txt").write_text("late\n")
    _git(work, "add", "-A")
    _git(work, *commit, "-m", "late")
    (seat / "workspace").mkdir(parents=True)
    (seat / "workspace" / "a.txt").write_text("a\n")
    folder.mkdir()
    roles = [
        {"name": n, "prompt": "go.md", "time_limit_sec": 5, "writes": [w]}
        for n, w in (("build", "workspace"), ("judge", "submission"))
    ]
    verdict = {"file": "submission/result.json", "key": "verdict", "pass": "pass"}
    plan = {"roles": roles, "verdict": verdict, "max_fix_rounds": 0}
    (folder / "team.json").write_text(json.dumps(plan))
    (folder / "go.md").write_text("Go")
    include = root / "gitconfig"
    include.write_text("")
    monkeypatch.setattr(role_relay, "GIT_INCLUDE", str(include), raising=False)
    monkeypatch.setattr(role_relay, "GIT_CREDENTIALS", str(root / "credentials"))
    monkeypatch.setattr(role_relay, "_HUB_GIT", f"git --git-dir={bare}")
    collect = role_relay._collect_script(str(seat), str(bare), ["workspace"], "build")
    env = {**os.environ, "REMOTE_USER": "build", "HOME": str(root)}
    running: list[subprocess.Popen[str]] = []

    def fifo(name: str, text: str = "") -> None:
        """Wait for a hook's signal, or release a hook, within a one-shot deadline."""
        step = f"echo {text} > {root / name}" if text else f"cat {root / name}"
        subprocess.run(["timeout", "10", "sh", "-c", step], check=True)

    def seat_exec(command: str, **kwargs: object) -> object:
        """Run only the collect; while its push waits, release the earlier push."""
        if command != collect:
            return SimpleNamespace(return_code=0)
        running.append(
            subprocess.Popen(
                ["sh", "-c", command], env=env, text=True, start_new_session=True
            )
        )
        fifo("held2")
        fifo("go1", "go")
        running[0].wait()
        fifo("go2", "go")
        return SimpleNamespace(return_code=running[1].wait())

    def hub_exec(command: str, **kwargs: object) -> object:
        """Run the boundary commits on the real repository; answer the rest."""
        if "update-ref" not in command:
            return SimpleNamespace(return_code=0, stdout="")
        done = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
        return SimpleNamespace(return_code=done.returncode, stdout=done.stdout)

    team = SimpleNamespace(
        _env=SimpleNamespace(
            environment_dir=root / "environment",
            team_git_url=str(bare),
            hub=SimpleNamespace(upload_bytes=AsyncMock()),
            service_exec=AsyncMock(side_effect=seat_exec),
            exec=AsyncMock(side_effect=hub_exec),
        ),
        workdir=str(seat),
        agents=["one", "two"],
        facing=str.upper,
        launch=Mock(),
        running=set(),
        runs={},
        _ckpt_lock=asyncio.Lock(),
    )
    relay = role_relay.RoleRelay()
    await relay.start(team)
    relay.prompt(team, "one", "Generic instruction")
    push = ["git", "-C", str(work), "push", "origin", "main"]
    running.append(
        subprocess.Popen(
            push, env=env, stderr=subprocess.PIPE, text=True, start_new_session=True
        )
    )
    try:
        fifo("held1")
        await relay.tick(team)
    finally:
        for process in running:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    assert running[0].returncode != 0
    assert running[0].stderr and "incorrect old value" in running[0].stderr.read()
    assert _git(bare, "log", "--format=%s", "main").split("\n") == [
        "end of build",
        "build",
        "reaped build",
        "base",
    ]
    assert _git(bare, "ls-tree", "-r", "--name-only", "main") == "workspace/a.txt"


@pytest.mark.parametrize(
    "include_text",
    [
        '[http "http://hub/"]\n extraHeader = "X-Test: one\\nrelay.note two"',
        '[http "example with spaces"]\n extraHeader = X-Test: two',
    ],
)
def test_collect_ignores_seat_include(
    role_relay: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    include_text: str,
) -> None:
    """A multiline value or spaced subsection must not supply collector settings."""
    root = tmp_path.resolve()
    bare, seat = root / "team.git", root / "seat"
    _git(root, "init", "--bare", "--initial-branch=main", str(bare))
    _git(root, "clone", str(bare), str(seat))
    _git(
        seat,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "--allow-empty",
        "-m",
        "seed",
    )
    _git(seat, "push", "origin", "main")
    (seat / "workspace").mkdir()
    (seat / "workspace/data").write_text("collected")
    include = root / "gitconfig"
    include.write_text(include_text + "\n")
    monkeypatch.setattr(role_relay, "GIT_INCLUDE", str(include), raising=False)
    collect = role_relay._collect_script(str(seat), str(bare), ["workspace"], "build")
    # Observe active setting names before the temporary Git directory is removed.
    names = subprocess.check_output(
        ["sh", "-c", collect + "; git config --list --name-only"], text=True
    )
    assert _git(bare, "show", "main:workspace/data") == "collected"
    assert not any(key.startswith(("http.", "relay.")) for key in names.splitlines())


@pytest.mark.parametrize("scope", ["global", "system"])
def test_collect_ignores_git_settings_the_role_wrote(
    role_relay: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope: str
) -> None:
    """A clean filter in a global or system Git config never runs during the collect."""
    root = tmp_path.resolve()
    bare, seed, team, home = (root / n for n in ("team.git", "seed", "team", "home"))
    _git(root, "init", "--bare", "--initial-branch=main", str(bare))
    _git(root, "init", "--initial-branch=main", str(seed))
    _git(
        seed,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "--allow-empty",
        "-m",
        "s",
    )
    _git(seed, "push", str(bare), "main")
    marker = root / "filter-ran"
    home.mkdir()
    config = home / ".gitconfig" if scope == "global" else root / "system.gitconfig"
    config.write_text(f'[filter "x"]\n\tclean = "touch {marker}; cat"\n')
    (team / "workspace").mkdir(parents=True)
    (team / "workspace" / ".gitattributes").write_text("* filter=x\n")
    (team / "workspace" / "a.txt").write_text("a\n")
    include = root / "gitconfig"
    include.write_text('[http "http://hub/"]\n\textraHeader = X-Hub: value\n')
    monkeypatch.setattr(role_relay, "GIT_INCLUDE", str(include), raising=False)
    monkeypatch.setattr(role_relay, "GIT_CREDENTIALS", str(root / "credentials"))
    collect = role_relay._collect_script(str(team), str(bare), ["workspace"], "build")
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    if scope == "system":
        env["GIT_CONFIG_SYSTEM"] = str(config)
    result = subprocess.run(
        ["sh", "-c", collect], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert _git(bare, "show", "main:workspace/a.txt") == "a"


@pytest.mark.skipif(
    not (shutil.which("unshare") and shutil.which("nsenter")),
    reason="needs Linux pid namespaces",
)
@pytest.mark.parametrize("detached", [False, True])
def test_reap_ends_leftovers_and_spares_live_commands(
    role_relay: ModuleType, tmp_path: Path, detached: bool
) -> None:
    """Orphans under PID 1 die; PID 1, a live exec and the reap's own job survive."""
    # Only ever inside the namespace: a host /proc holds far more processes.
    reap = "set -- /proc/[0-9]*; [ $# -lt 20 ] || exit 99; "
    reap += f'{role_relay._REAP}; echo "reaped $?"'
    go = tmp_path / "go"
    os.mkfifo(go)
    box_script = "setsid sh -c 'sleep 30 & echo ready; exec sleep 30' & "
    # A leftover that puts a newline in its own process name, as a role can.
    box_script += 'setsid sh -c \'printf "x\\ny" > /proc/$$/comm; sleep 30 & '
    box_script += "echo named; wait' & "
    if detached:
        # Like the harness's detached job: sh -c run, a subshell, then the command.
        job = f'read x < {go}; (sh -c {shlex.quote(reap)}); echo "job $?"'
        box_script += f"setsid sh -c {shlex.quote(job)} & "
    box = subprocess.Popen(
        ["unshare", "-Urpf", "--kill-child", "--mount-proc", "sh", "-c"]
        + [box_script + "exec sleep 30 >/dev/null"],
        stdout=subprocess.PIPE,
        text=True,
    )
    live = None
    try:
        assert box.stdout
        assert sorted(box.stdout.readline() for _ in "ab") == ["named\n", "ready\n"]
        children = Path(f"/proc/{box.pid}/task/{box.pid}/children")
        inner = children.read_text().split()[0]
        enter = ["nsenter", "-t", inner, "-U", "-p", "-m", "--preserve-credentials"]
        live = subprocess.Popen(
            [*enter, "sh", "-c", "echo ready; exec sleep 30"],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert live.stdout and live.stdout.readline() == "ready\n"
        if detached:
            go.write_text("go\n")
            assert [box.stdout.readline(), box.stdout.readline()] == [
                "reaped 0\n",
                "job 0\n",
            ]
        else:
            ran = subprocess.run(
                [*enter, "sh", "-c", reap], capture_output=True, text=True, check=True
            )
            assert ran.stdout == "reaped 0\n", ran.stderr
        listing = (
            "for s in /proc/[0-9]*/status; do (while read -r k v; do case $k in "
            'State:) st=${v%% *};; PPid:) echo "$st $v"; break;; esac; '
            'done < "$s"); done'
        )
        table = subprocess.run(
            [*enter, "sh", "-c", listing], capture_output=True, text=True, check=True
        ).stdout
        rows = [line.split() for line in table.splitlines()]
        assert sorted(ppid for state, ppid in rows if state != "Z") == ["0", "0", "0"]
        assert live.poll() is None
    finally:
        box.kill()
        box.wait()
        if live:
            live.kill()
            live.wait()


def test_refresh_clears_workspace_and_hidden_data(
    role_relay: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The workdir and ordinary hidden folders clear; a missing one is skipped."""
    root = tmp_path.resolve()
    for file in ("team/old.txt", "opt/datasets/spec/b.txt", "run/mnt/token"):
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        (root / file).write_text("data\n")
    hide = [str(root / path) for path in ("team", "opt/datasets", "missing")]
    clone = f"echo main > {root / 'team' / 'main.txt'}"
    result = _refresh(role_relay, monkeypatch, root, hide, [root / "run/mnt"], clone)
    assert result.returncode == 0, result.stderr
    assert [path.name for path in (root / "team").iterdir()] == [".git"]
    assert list((root / "opt" / "datasets").iterdir()) == []
    assert not (root / "missing").exists()
    assert (root / "run" / "mnt" / "token").is_file()
