from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "hooks" / "worktree_guard.py"
SPEC = importlib.util.spec_from_file_location("worktree_guard", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A real repository with one commit and a linked worktree under `.worktrees/`."""
    root = tmp_path / "general-environments"
    root.mkdir()

    def run(*args: str) -> None:
        """Run git in the new repository."""
        subprocess.run(args, cwd=root, check=True, capture_output=True)

    run("git", "init", "-q", "-b", "main")
    run(
        "git",
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "seed",
    )
    run("git", "worktree", "add", "-q", "-b", "feat/a", ".worktrees/a")
    return root


def event(command: object, cwd: Path) -> dict[str, object]:
    """A PreToolUse event shaped as Claude Code and Codex send a Bash call."""
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd),
    }


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add .worktrees/b",
        "git worktree add -b feat/b .worktrees/b origin/main",
        "git -C {root} worktree add --detach {root}/.worktrees/b",
        "git worktree list",
        "git status && ls ..",
        "echo 'git worktree add ../x'",
        "echo git worktree add ../x",
        'git worktree add "$PWD/.worktrees/b"',
        "git worktree add --orphan -b nb .worktrees/b",
        "git status # git worktree add ../x",
        "git worktree add -b feat \\\n  .worktrees/b",
        "cat > notes.md <<'EOF'\ngit worktree add ../x\nEOF",
        "cat <<-EOF > notes.md\n\tgit worktree add ../x\n\tEOF\ngit status",
    ],
)
def test_allows_worktrees_under_dot_worktrees_and_other_commands(
    repo: Path, command: str
) -> None:
    """A worktree inside `.worktrees/`, or no worktree at all, passes."""
    assert guard.decide(event(command.format(root=repo), repo)) is None


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add ../ge-stray",
        "git worktree add -b fix/x ../ge-stray origin/main",
        "git worktree add .worktree/singular",
        "git -C {root} worktree add {root}/../elsewhere",
        "cd .worktrees/a && git worktree add ../../../ge-stray",
        "bash -lc 'cd .worktrees/a && git worktree add ../../../ge-stray'",
        "git worktree add --orphan ../ge-stray",
        "git -c core.hooksPath=x worktree add ../ge-stray",
        "/usr/bin/git worktree add ../ge-stray",
        "GIT_TRACE=0 git worktree add ../ge-stray",
        "# make a worktree\ngit worktree add ../ge-stray",
        "echo foo#bar && git worktree add ../ge-stray",
        'target=../ge-stray; git worktree add "$target"',
        "git worktree add $(echo ../ge-stray)",
        "command git worktree add ../ge-stray",
        "exec git worktree add ../ge-stray",
        "(git worktree add ../ge-stray)",
        "(cd .worktrees/a); git worktree add ../ge-stray",
        "git worktree add ../ge-stray\necho '",
        "env -u GIT_DIR git worktree add ../ge-stray",
        "env -i -- git worktree add ../ge-stray",
        "n=$((1 << 2))\ngit worktree add ../ge-stray",
        "cat > notes.md <<EOF\ntext\nEOF\ngit worktree add ../ge-stray",
        "git \\\nworktree add ../ge-stray",
        "if [ ! -e ../ge-stray ]; then git worktree add ../ge-stray; fi",
        "for b in x; do git worktree add ../ge-stray; done",
        'repo="$PWD"; git -C "$repo" worktree add ../ge-stray',
        "# don't reuse the old folder\ngit worktree add ../ge-stray",
        'echo "#not a comment" && git worktree add ../ge-stray',
        "(cd .worktrees/a && git worktree add ../../../ge-stray)",
        "git worktree add ~nouser-xyz/x",
    ],
)
def test_refuses_a_worktree_anywhere_else(repo: Path, command: str) -> None:
    """Every other location is refused, and the reason names `.worktrees/`."""
    reason = guard.decide(event(command.format(root=repo), repo))
    assert reason is not None and f"{repo.resolve()}/.worktrees/" in reason


def test_a_linked_worktree_resolves_to_the_main_checkout(repo: Path) -> None:
    """From inside a linked worktree, `.worktrees/` still means the main checkout's."""
    inside = repo / ".worktrees" / "a"
    assert guard.decide(event("git worktree add ../c", inside)) is None
    assert guard.decide(event("git worktree add ../../ge-stray", inside)) is not None


def test_codex_list_command_is_read_as_its_script(repo: Path) -> None:
    """A command sent as `["bash", "-lc", script]` is judged by its script."""
    assert (
        guard.decide(event(["bash", "-lc", "git worktree add ../ge-stray"], repo))
        is not None
    )


def test_hook_prints_a_deny_decision(repo: Path) -> None:
    """Run as the hook, a refusal is the PreToolUse deny both tools read."""
    out = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(event("git worktree add ../ge-stray", repo)),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"


def test_hook_stays_silent_when_allowed_or_unreadable(repo: Path) -> None:
    """An allowed call or a non-JSON body prints nothing, so the call proceeds."""
    for body in (json.dumps(event("git worktree add .worktrees/b", repo)), "not json"):
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=body,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout == ""


RULES = Path(__file__).parents[2] / "scripts" / "hooks" / "session_rules.py"
RULES_SPEC = importlib.util.spec_from_file_location("session_rules", RULES)
assert RULES_SPEC is not None and RULES_SPEC.loader is not None
session_rules = importlib.util.module_from_spec(RULES_SPEC)
RULES_SPEC.loader.exec_module(session_rules)


def test_session_start_carries_the_checkouts_claude_md(repo: Path) -> None:
    """Run inside a worktree, the hook hands Codex that checkout's CLAUDE.md itself."""
    inside = repo / ".worktrees" / "a"
    (inside / "CLAUDE.md").write_text("1. Worktrees go under `.worktrees/`.\n")
    out = subprocess.run(
        [sys.executable, str(RULES)],
        cwd=inside,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.startswith("Rules from ")
    assert "1. Worktrees go under `.worktrees/`." in out


def test_session_start_is_silent_without_rules(repo: Path, tmp_path: Path) -> None:
    """Outside a repository, or in one with no CLAUDE.md, the hook adds nothing."""
    assert session_rules.rules_part(repo, 1) is None
    assert session_rules.rules_part(tmp_path, 1) is None


def test_rules_split_into_parts_codex_keeps_whole(repo: Path) -> None:
    """Long rules split at section breaks into parts under the limit, none lost."""
    inside = repo / ".worktrees" / "a"
    sections = [f"## Section {n}\n\n" + f"{n}. rule text\n" * 600 for n in range(4)]
    rules = "# Rules\n\n" + "\n".join(sections)
    (inside / "CLAUDE.md").write_text(rules)
    parts = [
        subprocess.run(
            [sys.executable, str(RULES), "--part", str(n)],
            cwd=inside,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for n in (1, 2, 3, 4, 5, 6)
    ]
    printed = [part for part in parts if part]
    assert len(printed) > 1 and all(len(part) <= 9_500 for part in printed)
    assert all(f"## Section {n}\n" in "".join(printed) for n in range(4))
    assert parts[-1] == ""


def test_last_wired_part_says_where_the_rest_is(repo: Path) -> None:
    """When the rules outgrow the wired parts, the last one names the file to read."""
    inside = repo / ".worktrees" / "a"
    sections = [f"## Section {n}\n\n" + f"{n}. rule text\n" * 600 for n in range(4)]
    (inside / "CLAUDE.md").write_text("# Rules\n\n" + "\n".join(sections))
    last = session_rules.rules_part(inside, 2, wired=2)
    assert last is not None and "read the rest of" in last
    assert "read the rest of" not in (
        session_rules.rules_part(inside, 1, wired=2) or ""
    )


def test_claude_hook_command_allows_calls_when_the_script_is_absent(
    tmp_path: Path,
) -> None:
    """Without the guard script (an older branch), the Claude hook lets calls run."""
    settings = json.loads((SCRIPT.parents[2] / ".claude" / "settings.json").read_text())
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    result = subprocess.run(
        ["sh", "-c", command],
        input="{}",
        env={"CLAUDE_PROJECT_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0 and result.stdout == ""


def test_rule_parts_join_back_into_the_whole_file() -> None:
    """Splitting never drops, cuts or repeats text, whatever the section sizes."""
    rules = "# Rules\n\n## Big\n\n" + "x" * 20_000 + "\n## Small\n\nok\n"
    parts = session_rules.split_parts(rules)
    assert "".join(parts) == rules
    assert all(len(part) <= session_rules.PART_CHARS for part in parts)


def test_session_start_ignores_a_symlinked_claude_md(repo: Path) -> None:
    """A CLAUDE.md linking elsewhere (say, the main checkout's .env) is not read."""
    inside = repo / ".worktrees" / "a"
    (repo / ".env").write_text("SECRET=1\n")
    (inside / "CLAUDE.md").symlink_to("../../.env")
    assert session_rules.rules_part(inside, 1) is None
