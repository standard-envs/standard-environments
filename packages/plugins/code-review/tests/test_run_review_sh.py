"""`run-review.sh` on an Off card, with no key, with a sign-in pick whose install and login copies
must not leak, and on which of a pull request's files reach the review."""

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "run-review.sh"


def _git(repo: Path, *args: str) -> str:
    """Run git in `repo` as a fixed author and return what it printed."""
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    done = subprocess.run(
        ["git", *who, *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _pull_request(tmp_path: Path) -> dict[str, str]:
    """A two-commit repository and the variables the action passes for its pull request."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    _git(repo, "commit", "-q", "-am", "head")
    # `python3` is this interpreter, whatever the machine's own `python3` is.
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    return {
        "PATH": path, "HOME": str(tmp_path), "GITHUB_WORKSPACE": str(repo),
        "RUNNER_TEMP": str(tmp_path / "temp"), "CR_BASE": base,
        "CR_HEAD": _git(repo, "rev-parse", "HEAD"), "CR_REPO": "o/r", "CR_PR": "7",
        "CR_DRY_RUN": str(tmp_path / "posted"),
    }  # fmt: skip


def test_a_card_set_to_off_ends_the_job_green_and_starts_no_reviewer(tmp_path: Path) -> None:
    """Off posts nothing: no install, no agent run and no payload, with exit 0."""
    env = _pull_request(tmp_path)
    order = tmp_path / "order"
    order.mkdir()
    (order / "order.json").write_text(json.dumps({"status": "off"}) + "\n")

    done = subprocess.run(
        ["bash", str(SCRIPT)], env={**env, "CR_ORDER": str(order)}, capture_output=True, text=True
    )

    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "temp" / "code-review" / "runs").exists()
    assert not (tmp_path / "posted").exists()
    assert not (tmp_path / "repo" / ".code-review-out").exists()


def test_a_job_with_no_se_key_fails_and_says_which_secret_to_set(tmp_path: Path) -> None:
    """Without the key the card cannot be read, so no review runs on a guess."""
    done = subprocess.run(
        ["bash", str(SCRIPT)], env=_pull_request(tmp_path), capture_output=True, text=True
    )

    assert done.returncode != 0
    assert "set the SE_API_KEY secret" in done.stderr
    assert not (tmp_path / "temp" / "code-review" / "runs").exists()


FAKE_ROW = """
[fake]
argv = ["python3", "-c", "print('reviewed nothing')"]
stdin = "closed"
metadata = "codex_rollout"
make_dirs = ["{home}/.codex"]

[fake.env]
HOME = "{home}"
CODEX_HOME = "{home}/.codex"

[fake.skills]
copy_to = "{home}/.agents/skills"

[fake.permissions]
sandbox = "workspace-write"
writable_roots = ["{workdir}"]
network = false
"""


def test_the_install_sees_no_token_and_no_agents_login_outlives_the_run(tmp_path: Path) -> None:
    """The row's install runs outside the checkout without the job's tokens, and each agent's
    copy of the sign-in is gone when the script ends, so `keep-run` uploads none."""
    env = _pull_request(tmp_path)
    order, seen = tmp_path / "order", tmp_path / "seen"
    (order / "home" / ".codex").mkdir(parents=True)
    (order / "home" / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"a": "t" * 40}}))
    (order / "run.env").write_text("")
    install = f'pwd > "{seen}.cwd"; env | cut -d= -f1 > "{seen}.names"'
    facts = {"status": "ok", "runner": "fake", "credential": "sign_in", "model": "m",
             "effort": "high", "install": install}  # fmt: skip
    (order / "order.json").write_text(json.dumps(facts) + "\n")
    registry = tmp_path / "runners.toml"
    registry.write_text(FAKE_ROW)
    env |= {"CR_ORDER": str(order), "CR_REGISTRY": str(registry), "GITHUB_TOKEN": "g" * 40,
            "SE_API_KEY": "s" * 40}  # fmt: skip

    done = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    runs = tmp_path / "temp" / "code-review" / "runs"
    names = Path(f"{seen}.names").read_text().split()
    assert "GITHUB_TOKEN" not in names and "SE_API_KEY" not in names and "PATH" in names
    assert Path(f"{seen}.cwd").read_text().strip() != str(tmp_path / "repo")
    # The fake agent leaves no session record, so the review fails; its run folder is still kept.
    assert done.returncode != 0 and list(runs.glob("*/review.json")), done.stderr
    assert not list(runs.rglob("auth.json")) and not list(runs.rglob("home"))


# Stands in for python3: records the review command's arguments, posts nothing, and runs every
# other step (reading the order) with the real interpreter.
FAKE_PYTHON = """#!/bin/sh
case "$3" in
  review_core.cli) printf '%s\\0' "$@" > "$CR_TEST_RECORD"; exit 0 ;;
  review_core.ci.github) exit 0 ;;
esac
exec "{python}" "$@"
"""
# Stands in for git, failing `check-attr` as a git older than 2.40 does on --source.
FAKE_GIT = """#!/bin/sh
for arg in "$@"; do [ "$arg" = check-attr ] && exit 129; done
exec "{git}" "$@"
"""
BASE_FILES = {
    ".gitattributes": "gen/** linguist-generated\nvendor/** linguist-vendored=true\n",
    "keep.py": "a = 1\n", "gone.py": "b = 2\n", "self.py": "c = 3\n",
    "gen/out.txt": "generated\n", "vendor/lib.js": "lib\n",
}  # fmt: skip


def _reviewed(tmp_path: Path, head_files: dict[str, str | None], fake_git: bool = False):
    """Run the script on a pull request that writes `head_files` over BASE_FILES (None deletes)
    and return (the finished script, the `--path=` arguments the review got, or None)."""
    env = _pull_request(tmp_path)
    repo = Path(env["GITHUB_WORKSPACE"])
    for name, text in BASE_FILES.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base files")
    base = _git(repo, "rev-parse", "HEAD")
    for name, text in head_files.items():
        if text is None:
            (repo / name).unlink()
        else:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "the change")
    bin_dir, order, record = tmp_path / "bin", tmp_path / "order", tmp_path / "review-args"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(FAKE_PYTHON.replace("{python}", sys.executable))
    (bin_dir / "python3").chmod(0o755)
    if fake_git:
        (bin_dir / "git").write_text(FAKE_GIT.replace("{git}", shutil.which("git")))
        (bin_dir / "git").chmod(0o755)
    (order / "home").mkdir(parents=True)
    (order / "run.env").write_text("")
    facts = {"status": "ok", "runner": "fake", "credential": "api_key", "model": "m",
             "effort": "high", "install": ""}  # fmt: skip
    (order / "order.json").write_text(json.dumps(facts) + "\n")
    env |= {
        "CR_BASE": base,
        "CR_HEAD": _git(repo, "rev-parse", "HEAD"),
        "CR_ORDER": str(order),
        "CR_TEST_RECORD": str(record),
        "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
    }

    done = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    if not record.exists():
        return done, None
    args = record.read_text().split("\0")
    return done, sorted(a.removeprefix("--path=") for a in args if a.startswith("--path="))


def test_every_changed_file_reaches_the_review_as_itself(tmp_path: Path) -> None:
    """Names with spaces, non-ASCII letters or a leading dash arrive whole, and a deleted file
    counts; the review tool's own folders and files marked generated or vendored do not."""
    done, paths = _reviewed(tmp_path, {
        "keep.py": "a = 10\n", "gone.py": None, "with space.py": "s\n", "naïve.py": "n\n",
        "-rf.py": "r\n", "gen/out.txt": "again\n", "vendor/lib.js": "lib 2\n",
        ".code-review/tool.py": "t\n", ".code-review-out/findings.json": "{}\n",
    })  # fmt: skip

    assert done.returncode == 0, done.stderr
    assert paths == ["-rf.py", "gone.py", "keep.py", "naïve.py", "with space.py"]


def test_the_skip_marks_are_read_from_the_base_so_a_change_cannot_skip_itself(
    tmp_path: Path,
) -> None:
    """A change that marks its own file generated is still reviewed, mark and all."""
    attributes = BASE_FILES[".gitattributes"] + "self.py linguist-generated\n"
    done, paths = _reviewed(tmp_path, {".gitattributes": attributes, "self.py": "c = 30\n"})

    assert done.returncode == 0, done.stderr
    assert paths == [".gitattributes", "self.py"]


def test_a_change_of_only_generated_files_ends_green_with_no_review(tmp_path: Path) -> None:
    """Nothing left to review starts no reviewer and says why."""
    done, paths = _reviewed(tmp_path, {"gen/out.txt": "again\n", "vendor/lib.js": "lib 2\n"})

    assert done.returncode == 0, done.stderr
    assert paths is None
    assert "nothing to review" in done.stdout


def test_a_git_that_cannot_read_the_skip_marks_fails_the_run(tmp_path: Path) -> None:
    """Skipping on an error would pass a change nobody reviewed, so the run fails closed."""
    done, paths = _reviewed(tmp_path, {"keep.py": "a = 10\n"}, fake_git=True)

    assert done.returncode == 2
    assert paths is None
    assert "could not read the skip marks" in done.stderr


class _Order(http.server.BaseHTTPRequestHandler):
    """Answers every POST with the server's `order`, as the platform answers a card's order."""

    def do_POST(self) -> None:
        """Send the order as JSON."""
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps(self.server.order).encode()  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        """Keep the server's request lines out of the test output."""


def test_the_order_it_fetches_does_not_outlive_the_script(tmp_path: Path) -> None:
    """A fetched sign-in order lays out a login copy and run.env; both are gone when the script
    exits, here when the row's install fails after the order was laid out."""
    work = tmp_path / "temp" / "code-review"
    login, seen = work / "order" / "home" / ".codex" / "auth.json", tmp_path / "seen"
    install = f'install = \'cp "{login}" "{seen}"; exit 3\''
    row = f'[fake]\nharness = "fake"\ncredential = "sign_in"\n{install}\n'
    registry = tmp_path / "runners.toml"
    registry.write_text(FAKE_ROW.replace("[fake]\n", row, 1))
    order = {"harness": "fake", "credential": "sign_in", "model": "m", "effort": "high",
             "files": {".codex/auth.json": json.dumps({"tokens": {"a": "t" * 40}})},
             "env": {"FAKE_TOKEN": "f" * 40}, "key_env": None}  # fmt: skip
    server = http.server.HTTPServer(("127.0.0.1", 0), _Order)
    server.order = order  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    env = _pull_request(tmp_path)
    env |= {"SE_API_KEY": "k" * 20, "CR_REGISTRY": str(registry), "CR_API_URL": url}

    try:
        done = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    finally:
        server.shutdown()

    assert done.returncode != 0
    assert seen.is_file(), done.stderr  # the login copy was there when the install ran
    assert not (work / "order").exists()
