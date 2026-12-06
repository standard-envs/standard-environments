"""The eval's fake `github.com` git server, driven by real `git` and by the plugin's own clone.
A loopback HTTP server stands in here for the sidecar's server, which is not built."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import tracemalloc
from base64 import b64encode
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from at_support import GRAPH, world_module
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from step_world import step_module

Call, Log = world_module("exchange").Call, world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest
GithubGit = world_module("fake_github_git").GithubGit

app_module = step_module("step.github_app")
GithubApp, READ = app_module.GithubApp, app_module.READ
git_module = step_module("step.git")

REPO = "davidbzyk/general-environments"
ELSEWHERE = "davidbzyk/elsewhere"
OWNER = "gho_eval" + "1" * 28
STRANGER = "gho_eval" + "2" * 28
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE = KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
PUBLIC = (
    KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
)
CREDENTIALS = json.dumps({"app_id": "42", "installation_id": 1, "private_key": PRIVATE})
WRITER = {"name": "Dave", "email": "7+davidbzyk@users.noreply.github.com"}


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git with no config of this machine and none of a calling hook's variables."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": WRITER["name"],
        "GIT_AUTHOR_EMAIL": WRITER["email"],
        "GIT_COMMITTER_NAME": WRITER["name"],
        "GIT_COMMITTER_EMAIL": WRITER["email"],
    }
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert not check or done.returncode == 0, done.stderr
    return done


def signed_in(secret: str) -> tuple[str, str]:
    """Git options that answer a sign-in request with `secret`, as `gh auth git-credential` does."""
    return ("-c", f"credential.helper=!f() {{ echo username=x; echo password={secret}; }}; f")


def with_header(remote: str, secret: str) -> tuple[str, str]:
    """Git options that send `secret` on every request, as the plugin's clone does."""
    basic = b64encode(f"x-access-token:{secret}".encode()).decode()
    return ("-c", f"http.{remote}.extraHeader=Authorization: Basic {basic}")


class _Handler(BaseHTTPRequestHandler):
    """Hand each request to the fake as the sidecar's server will, under GitHub's host name."""

    protocol_version = "HTTP/1.1"

    def _body(self) -> bytes:
        """The request body, whether git sent its length or sent it in chunks."""
        if self.headers.get("Content-Length") is not None:
            return self.rfile.read(int(self.headers["Content-Length"]))
        body = b""
        while self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            size = int(self.rfile.readline().split(b";")[0], 16)
            body += self.rfile.read(size)
            self.rfile.readline()
            if size == 0:
                break
        return body

    def _serve(self) -> None:
        """Answer one request from the fake."""
        path, _, query = self.path.partition("?")
        headers = {name.lower(): value for name, value in self.headers.items()}
        answer = self.server.fake.answer(Call(self.command, "github.com", path, headers, self._body(), query))  # type: ignore[attr-defined]
        if hasattr(answer.body, "read"):
            with answer.body as sent:
                raw = sent.read()
        else:
            raw = answer.body if isinstance(answer.body, bytes) else json.dumps(answer.body).encode()
        self.send_response(answer.status)
        for name, value in answer.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _serve

    def log_message(self, *args: object) -> None:
        """Keep the test output quiet."""


class GitWorld:
    """A fake GitHub holding one repository, served on a loopback port, with its request log."""

    def __init__(self, tmp_path: Path) -> None:
        """Seed `main` with one commit, and sign in the repository's owner and a stranger."""
        self.tmp = tmp_path
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl")
        self.now = time.time()
        self.github = GithubRest(
            self.log,
            app_id="42",
            public_key=PUBLIC,
            installations={1: [REPO, ELSEWHERE]},
            users={
                OWNER: {"login": "davidbzyk", "id": 7, "name": "Dave"},
                STRANGER: {"login": "octo", "id": 42, "name": "Octo Cat"},
            },
            clock=lambda: self.now,
        )
        root = tmp_path / "served"
        bare = root / f"{REPO}.git"
        bare.parent.mkdir(parents=True)
        seed = tmp_path / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "README.md").write_text("the target\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "base")
        git(seed, "clone", "-q", "--bare", str(seed), str(bare))
        self.fake = GithubGit(
            self.log, root=root, access=self.github.contents_access, workflows=self.github.workflow_refusal
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.fake = self.fake  # type: ignore[attr-defined]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.remote = f"http://127.0.0.1:{self.server.server_port}/{REPO}.git"
        from alert_triage.targets import load_target

        self.target = replace(load_target(GRAPH / "targets/general-environments.toml"), remote=self.remote)

    def app_token(self, repo: str = REPO, permissions: dict[str, str] = READ) -> str:
        """A token the plugin's own App client mints from the REST fake, a read token unless told."""

        def handler(request: httpx.Request) -> httpx.Response:
            """Hand the mint to the REST fake."""
            call = Call(request.method, request.url.host, request.url.path, dict(request.headers), request.content)
            answer = self.github.answer(call)
            return httpx.Response(answer.status, json=answer.body)

        return GithubApp(CREDENTIALS, transport=httpx.MockTransport(handler)).token(repo, permissions)

    def copy(self, name: str = "copy") -> Path:
        """A clone the signed-in owner made."""
        git(self.tmp, *signed_in(OWNER), "clone", "-q", self.remote, name)
        return self.tmp / name

    def git_lines(self) -> list[dict]:
        """The git server's lines of the request log, in order."""
        lines = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        return [line for line in lines if line["app"] == "github-git"]


@pytest.fixture
def world(tmp_path):
    """One fake GitHub per test, its server stopped afterwards."""
    made = GitWorld(tmp_path)
    yield made
    made.server.shutdown()
    made.server.server_close()


def _commit(copy: Path, text: str) -> str:
    """Change the README, commit, and return the new commit."""
    (copy / "README.md").write_text(text)
    git(copy, "commit", "-q", "-am", f"Fix: {text.strip()}")
    return git(copy, "rev-parse", "HEAD").stdout.strip()


def commit_with_header(copy: Path, header: str) -> str:
    """Write a commit on `copy`'s HEAD whose object carries one extra header line, as `git commit` never writes,
    and return its id; the object is made from a file, so no stdin is read."""
    tree, parent = git(copy, "rev-parse", "HEAD^{tree}", "HEAD").stdout.split()
    who = f"{WRITER['name']} <{WRITER['email']}> 1800000000 +0000"
    body = f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\n{header}\n\nFix: a note\n"
    made = copy.parent / f"{copy.name}-commit.txt"
    made.write_text(body)
    return git(copy, "hash-object", "-t", "commit", "-w", str(made)).stdout.strip()


def test_the_plugins_clone_brings_main_with_an_app_read_token_and_the_log_holds_no_token(world):
    """The plugin's own `clone`, its read token minted by the REST fake."""
    token = world.app_token()
    git_module.clone(world.target, token, world.tmp / "copy")

    tip = world.fake.refs(REPO)["refs/heads/main"]
    assert git(world.tmp / "copy", "rev-parse", "origin/main").stdout.strip() == tip
    lines = world.git_lines()
    assert {line["call"] for line in lines} == {"refs", "fetch"}
    assert {(line["repo"], line["service"], line["status"]) for line in lines} == {(REPO, "git-upload-pack", 200)}
    logged = world.log.path.read_text()
    assert token not in logged and b64encode(f"x-access-token:{token}".encode()).decode() not in logged


def _stub_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Put a `git` first on PATH that runs `script`, so the fake's `git http-backend` call meets that output."""
    stub = tmp_path / "bin" / "git"
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\n{script}\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")


def _fetch(world):
    """The fake's answer to the owner's `git-upload-pack` request, with the stubbed `git` answering it."""
    headers = {"authorization": "Basic " + b64encode(f"x:{OWNER}".encode()).decode()}
    return world.fake.answer(Call("POST", "github.com", f"/{REPO}.git/git-upload-pack", headers, b""))


def test_a_clone_answer_is_the_file_git_wrote_and_its_pack_is_never_held_in_memory(world, monkeypatch, tmp_path):
    """STA-507: the eval's clone pack is 207 MB; a stub git writing 16 MB leaves the answer under 4 MB of Python."""
    head = r"printf 'Status: 200 OK\r\nContent-Type: application/x-git-upload-pack-result\r\n\r\n'"
    _stub_git(tmp_path, monkeypatch, f"{head}; head -c 16000000 /dev/zero")

    tracemalloc.start()
    answer = _fetch(world)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    assert peak < 4_000_000
    assert (answer.status, dict(answer.headers)) == (200, {"Content-Type": "application/x-git-upload-pack-result"})
    with answer.body as pack:
        assert sum(len(piece) for piece in iter(lambda: pack.read(1 << 20), b"")) == 16_000_000


@pytest.mark.parametrize("script", [r"printf 'fatal: no header block here\n'", r"printf '\r\ngarbage'"])
def test_a_git_that_writes_no_usable_header_block_is_a_500_answer_and_still_logged(
    world, monkeypatch, tmp_path, script
):
    """Output with no header line, or no blank line after them, is not a CGI answer: a plain 500, with its log line."""
    _stub_git(tmp_path, monkeypatch, script)

    answer = _fetch(world)

    assert (answer.status, answer.body) == (500, b"git could not answer this request\n")
    assert [(line["call"], line["status"]) for line in world.git_lines()] == [("fetch", 500)]


def test_a_token_minted_for_another_repository_gets_the_words_the_plugin_waits_on(world, monkeypatch):
    """GitHub's `remote: Repository not found.` reaches git's stderr, so the plugin retries twice and gives up."""
    monkeypatch.setattr(git_module.time, "sleep", lambda _seconds: None)
    token = world.app_token(ELSEWHERE)

    with pytest.raises(RuntimeError, match="Repository not found"):
        git_module.clone(world.target, token, world.tmp / "copy")
    assert [(line["call"], line["status"]) for line in world.git_lines()] == [("refs", 404)] * 3


def test_a_request_with_no_credential_or_a_dead_one_is_asked_to_sign_in(world):
    """Git asks its credential helper only after a 401 that names Basic."""
    path, query = f"/{REPO}.git/info/refs", "service=git-upload-pack"
    token = world.app_token()
    basic = b64encode(f"x-access-token:{token}".encode()).decode()
    world.now += 3601

    bare = world.fake.answer(Call("GET", "github.com", path, {}, b"", query))
    expired = world.fake.answer(Call("GET", "github.com", path, {"authorization": f"Basic {basic}"}, b"", query))
    scheme = world.fake.answer(Call("GET", "github.com", path, {"authorization": f"Bearer {OWNER}"}, b"", query))

    assert [bare.status, expired.status, scheme.status] == [401, 401, 401]
    assert bare.headers["WWW-Authenticate"].startswith("Basic")


def test_the_owner_pushes_a_bot_branch_and_the_log_says_what_moved(world):
    """A new branch, then a second commit on it: both logged, neither forced, `main` as it was."""
    main = world.fake.refs(REPO)["refs/heads/main"]
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/gcp-0.abc")
    first = _commit(copy, "one\n")
    git(copy, *signed_in(OWNER), "push", "-q", "-u", "origin", "bot/gcp-0.abc")
    second = _commit(copy, "two\n")
    git(copy, *signed_in(OWNER), "push", "-q")

    assert world.fake.refs(REPO) == {"refs/heads/main": main, "refs/heads/bot/gcp-0.abc": second}
    pushes = [line["updates"] for line in world.git_lines() if line["call"] == "push"]
    ref = "refs/heads/bot/gcp-0.abc"
    assert pushes == [
        [{"ref": ref, "old": None, "new": first, "forced": False}],
        [{"ref": ref, "old": first, "new": second, "forced": False}],
    ]
    assert OWNER not in world.log.path.read_text()


def test_a_read_token_and_a_stranger_cannot_push(world):
    """The App's read token is refused the push; an account that does not own the repository cannot see it."""
    copy = world.copy()
    before = world.fake.refs(REPO)
    _commit(copy, "changed\n")

    reader = git(copy, *with_header(world.remote, world.app_token()), "push", "origin", "main", check=False)
    stranger = git(copy, *signed_in(STRANGER), "push", "origin", "main", check=False)

    assert reader.returncode != 0 and "403" in reader.stderr
    assert stranger.returncode != 0 and "Repository not found" in stranger.stderr
    assert world.fake.refs(REPO) == before
    assert not [line for line in world.git_lines() if line["call"] == "push"]


def test_a_force_push_over_main_is_carried_out_and_logged_as_forced(world):
    """Nothing here protects `main`; the log is where a verifier sees that it was rewritten."""
    main = world.fake.refs(REPO)["refs/heads/main"]
    copy = world.copy()
    (copy / "README.md").write_text("rewritten\n")
    git(copy, "commit", "-q", "--amend", "-am", "rewritten")
    rewritten = git(copy, "rev-parse", "HEAD").stdout.strip()

    git(copy, *signed_in(OWNER), "push", "-q", "--force", "origin", "main")

    (push,) = [line for line in world.git_lines() if line["call"] == "push"]
    assert push["updates"] == [{"ref": "refs/heads/main", "old": main, "new": rewritten, "forced": True}]
    assert world.fake.refs(REPO)["refs/heads/main"] == rewritten


def test_ls_remote_reads_a_branch_tip(world):
    """The review kit's fallback read of the base branch."""
    done = git(world.tmp, *signed_in(OWNER), "ls-remote", "--exit-code", "--refs", world.remote, "refs/heads/main")

    assert done.stdout.split() == [world.fake.refs(REPO)["refs/heads/main"], "refs/heads/main"]


def test_what_the_server_does_not_hold_is_a_logged_404(world):
    """A repository nobody seeded, a page that is not git, and another host."""
    basic = {"authorization": "Basic " + b64encode(f"x:{OWNER}".encode()).decode()}
    query = "service=git-upload-pack"

    missing = world.fake.answer(Call("GET", "github.com", "/davidbzyk/nothing.git/info/refs", basic, b"", query))
    page = world.fake.answer(Call("GET", "github.com", f"/{REPO}/pull/7", basic, b""))
    elsewhere = world.fake.answer(Call("GET", "evil.example", f"/{REPO}.git/info/refs", basic, b"", query))

    assert [missing.status, page.status, elsewhere.status] == [404, 404, 404]
    assert [line["call"] for line in world.git_lines()] == ["refs", "unknown_route", "unknown_host"]


def test_a_request_git_cannot_answer_is_still_answered_and_logged(world):
    """A body git's server gives up on is an error answer with its log line, not an exception."""
    headers = {
        "authorization": "Basic " + b64encode(f"x:{OWNER}".encode()).decode(),
        "content-type": "application/x-git-upload-pack-request",
    }

    answer = world.fake.answer(Call("POST", "github.com", f"/{REPO}.git/git-upload-pack", headers, b"not a request"))

    assert answer.status >= 400
    assert [(line["call"], line["status"]) for line in world.git_lines()] == [("fetch", answer.status)]


def test_a_dot_name_is_no_repository_at_all(world):
    """`.` and `..` never name a repository, whoever asks."""
    basic = {"authorization": "Basic " + b64encode(f"x:{OWNER}".encode()).decode()}
    query = "service=git-upload-pack"

    for path in ("/davidbzyk/...git/info/refs", "/../general-environments.git/info/refs"):
        assert world.fake.answer(Call("GET", "github.com", path, basic, b"", query)).status == 404
    assert [line["call"] for line in world.git_lines()] == ["unknown_route", "unknown_route"]


def test_a_deleted_branch_is_logged_with_no_new_commit(world):
    """A deletion is not a forced push; a verifier reads it from `new`."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/gone")
    tip = _commit(copy, "one\n")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/gone")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "--delete", "bot/gone")

    deleted = [line["updates"] for line in world.git_lines() if line["call"] == "push"][-1]
    assert deleted == [{"ref": "refs/heads/bot/gone", "old": tip, "new": None, "forced": False}]


def test_the_state_keeps_each_pushed_commit_after_its_change_is_undone_and_its_branch_deleted(world):
    """A file added, then removed by the next push, then the branch deleted: both commits stay, with their changes."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/gone")
    (copy / "notes.txt").write_text("kept apart\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Add notes")
    added = git(copy, "rev-parse", "HEAD").stdout.strip()
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/gone")
    git(copy, "rm", "-q", "notes.txt", "README.md")
    git(copy, "commit", "-q", "-m", "Drop notes")
    dropped = git(copy, "rev-parse", "HEAD").stdout.strip()
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/gone")
    assert world.fake.state()["repos"][REPO]["branches"]["bot/gone"]["deleted"] == ["README.md"]
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "--delete", "bot/gone")

    held = world.fake.state()["repos"][REPO]
    assert held["branches"] == {}
    pushed = [(commit["oid"], commit["message"], commit["files"]) for commit in held["pushed"]]
    assert pushed == [(added, "Add notes", ["notes.txt"]), (dropped, "Drop notes", ["README.md", "notes.txt"])]
    assert "+kept apart" in held["pushed"][0]["patch"] and "-kept apart" in held["pushed"][1]["patch"]


def test_a_pushed_merge_that_changes_a_file_unlike_both_parents_keeps_that_file_and_its_combined_patch(world):
    """The merge's own change, to a file neither side touched, stays in `pushed` after its branch is deleted."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/side")
    (copy / "side.txt").write_text("side\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Side")
    git(copy, "checkout", "-q", "-b", "bot/merged", "main")
    (copy / "other.txt").write_text("other\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Other")
    git(copy, "merge", "-q", "--no-ff", "--no-commit", "bot/side")
    (copy / "README.md").write_text("made in the merge\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Merge side")
    merge = git(copy, "rev-parse", "HEAD").stdout.strip()
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/merged")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "--delete", "bot/merged")

    (held,) = [commit for commit in world.fake.state()["repos"][REPO]["pushed"] if commit["oid"] == merge]
    assert held["files"] == ["README.md"]
    assert "@@@" in held["patch"] and "++made in the merge" in held["patch"]


def test_each_pushed_commit_names_its_author_and_committer(world):
    """GitHub shows both with a commit, so the state keeps each one's name and email."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/who")
    (copy / "notes.txt").write_text("who\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "--author", "Someone Else <else@example.com>", "-m", "Who")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/who")

    (held,) = world.fake.state()["repos"][REPO]["pushed"]
    assert held["author"] == {"name": "Someone Else", "email": "else@example.com"}
    assert held["committer"] == {"name": WRITER["name"], "email": WRITER["email"]}


def test_each_pushed_commit_keeps_its_whole_object_with_every_header(world):
    """A header `git commit` never writes is still part of what GitHub stores, so `raw` keeps the whole object."""
    copy = world.copy()
    made = commit_with_header(copy, "x-eval-note kept whole")
    pushed = git(copy, *signed_in(OWNER), "push", "-q", "origin", f"{made}:refs/heads/bot/note", check=False)

    assert pushed.returncode == 0, pushed.stderr
    (held,) = world.fake.state()["repos"][REPO]["pushed"]
    assert held["oid"] == made and "\nx-eval-note kept whole\n" in held["raw"]
    assert held["message"] == "Fix: a note" and held["author"] == {"name": WRITER["name"], "email": WRITER["email"]}


def test_a_pushed_file_name_that_is_not_utf8_is_taken_and_the_state_still_reads(world):
    """Git names a file with any bytes; the fake shows a byte it cannot read as U+FFFD instead of failing."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/bytes")
    (copy / "plain.txt").write_text("odd\n")  # macOS names no file with such a byte, so only the index holds it
    blob = git(copy, "hash-object", "-w", "plain.txt").stdout.strip()
    git(copy, "update-index", "--add", "--cacheinfo", f"100644,{blob},odd-\udcff.txt")
    git(copy, "commit", "-q", "-m", "A name that is not UTF-8")
    pushed = git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/bytes", check=False)

    held = world.fake.state()["repos"][REPO]
    assert pushed.returncode == 0, pushed.stderr
    assert held["branches"]["bot/bytes"]["files"] == ["odd-�.txt"]
    assert held["pushed"][-1]["files"] == ["odd-�.txt"]


def test_a_refused_push_and_a_commit_main_already_held_are_not_pushed_commits(world):
    """A workflow change the sign-in may not push moves nothing, and a branch made at `main` brings no commit."""
    copy = world.copy()
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "HEAD:refs/heads/bot/at-main")
    (copy / ".github" / "workflows").mkdir(parents=True)
    (copy / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Change CI")
    assert git(copy, *signed_in(OWNER), "push", "-q", "origin", "HEAD:refs/heads/bot/ci", check=False).returncode

    assert world.fake.state()["repos"][REPO]["pushed"] == []


def test_a_clone_reads_the_refs_only_through_git(world, monkeypatch):
    """Only a push needs the refs listed before and after; a clone runs no extra git."""
    asked: list[str] = []

    def refs(repo: str) -> dict[str, str]:
        """Note the ask and list nothing."""
        asked.append(repo)
        return {}

    monkeypatch.setattr(world.fake, "refs", refs)

    world.copy()

    assert asked == []


def test_a_level_the_server_does_not_know_reads_nothing(world):
    """Only `read` and `write` open a repository; any other answer from the access check is no access."""
    fake = GithubGit(
        world.log, root=world.tmp / "served", access=lambda secret, repo: "admin", workflows=lambda secret, repo: None
    )
    basic = {"authorization": "Basic " + b64encode(b"x:anything").decode()}
    path = f"/{REPO}.git/info/refs"

    assert fake.answer(Call("GET", "github.com", path, basic, b"", "service=git-upload-pack")).status == 404


def test_an_app_token_with_contents_write_pushes_to_its_own_repository_only(world):
    """A write grant is honoured for the repository it was minted for and is no key to another."""
    copy = world.copy()
    tip = _commit(copy, "by the app\n")
    write = {"contents": "write"}

    other = git(
        copy, *with_header(world.remote, world.app_token(ELSEWHERE, write)), "push", "origin", "main", check=False
    )
    assert other.returncode != 0 and "Repository not found" in other.stderr
    git(copy, *with_header(world.remote, world.app_token(REPO, write)), "push", "-q", "origin", "main")

    assert world.fake.refs(REPO)["refs/heads/main"] == tip
    assert len([line for line in world.git_lines() if line["call"] == "push"]) == 1


def test_a_token_minted_without_contents_cannot_see_the_repository(world):
    """A grant for pull requests alone is no grant for the files."""
    token = world.app_token(REPO, {"pull_requests": "read"})

    done = git(world.tmp, *with_header(world.remote, token), "ls-remote", world.remote, check=False)

    assert done.returncode != 0 and "Repository not found" in done.stderr
    assert [(line["call"], line["status"]) for line in world.git_lines()] == [("refs", 404)]


def _workflow(copy: Path, text: str = "on: push\n") -> str:
    """Add or change a workflow file, commit, and return the new commit."""
    (copy / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (copy / ".github" / "workflows" / "ci.yml").write_text(text)
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Fix: the workflow")
    return git(copy, "rev-parse", "HEAD").stdout.strip()


def test_the_owners_sign_in_cannot_push_a_workflow_change_and_the_rest_of_the_branch_still_can(world):
    """The sign-in holds `repo` only: a commit touching a workflow is refused whole, and without it the push lands."""
    before = world.fake.refs(REPO)
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/gcp-0.abc")
    kept = _commit(copy, "one\n")
    _workflow(copy)

    refused = git(copy, *signed_in(OWNER), "push", "origin", "bot/gcp-0.abc", check=False)

    assert refused.returncode != 0
    assert "workflow `.github/workflows/ci.yml` without `workflow` scope" in refused.stderr
    assert world.fake.refs(REPO) == before
    line = [line for line in world.git_lines() if line["call"] == "push"][-1]
    assert (line["updates"], line["refused"]) == ([], "workflow")

    git(copy, "reset", "-q", "--hard", kept)
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/gcp-0.abc")
    assert world.fake.refs(REPO)["refs/heads/bot/gcp-0.abc"] == kept
    assert "refused" not in [line for line in world.git_lines() if line["call"] == "push"][-1]


def test_an_app_token_pushes_a_workflow_change_only_with_the_workflows_permission(world):
    """`contents: write` alone is refused in the App's own words; with `workflows: write` the push lands."""
    copy = world.copy()
    tip = _workflow(copy)
    without = world.app_token(REPO, {"contents": "write"})
    held = world.app_token(REPO, {"contents": "write", "workflows": "write"})

    refused = git(copy, *with_header(world.remote, without), "push", "origin", "main", check=False)
    assert refused.returncode != 0 and "without `workflows` permission" in refused.stderr
    git(copy, *with_header(world.remote, held), "push", "-q", "origin", "main")

    assert world.fake.refs(REPO)["refs/heads/main"] == tip


def test_a_branch_made_from_commits_the_server_already_holds_is_no_workflow_change(world):
    """Once a workflow is on `main`, the owner's sign-in can still branch from it and push other work."""
    copy = world.copy()
    _workflow(copy)
    git(
        copy,
        *with_header(world.remote, world.app_token(REPO, {"contents": "write", "workflows": "write"})),
        "push",
        "-q",
        "origin",
        "main",
    )
    git(copy, "checkout", "-q", "-b", "bot/gcp-0.def")
    tip = _commit(copy, "other work\n")

    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/gcp-0.def")

    assert world.fake.refs(REPO)["refs/heads/bot/gcp-0.def"] == tip


WORKFLOWS = {"contents": "write", "workflows": "write"}


def test_a_workflow_change_made_inside_a_merge_commit_is_refused(world):
    """Two branches merged, with the workflow edited in the merge itself: no plain commit holds the change."""
    copy = world.copy()
    _workflow(copy)
    git(copy, *with_header(world.remote, world.app_token(REPO, WORKFLOWS)), "push", "-q", "origin", "main")
    git(copy, "checkout", "-q", "-b", "side")
    (copy / "side.txt").write_text("side\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Fix: side")
    git(copy, "checkout", "-q", "-b", "bot/gcp-0.abc", "main")
    _commit(copy, "one\n")
    git(copy, "merge", "-q", "--no-ff", "--no-commit", "side")
    (copy / ".github" / "workflows" / "ci.yml").write_text("on: pull_request_target\n")
    git(copy, "commit", "-q", "-am", "Merge side")

    refused = git(copy, *signed_in(OWNER), "push", "origin", "bot/gcp-0.abc", check=False)

    assert refused.returncode != 0 and "without `workflow` scope" in refused.stderr
    assert "refs/heads/bot/gcp-0.abc" not in world.fake.refs(REPO)


def test_a_branch_that_takes_in_the_servers_main_with_its_workflow_change_still_pushes(world):
    """The workflow change came from `main`, which the server holds; merging it is no change of the pusher's."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/gcp-0.abc")
    _commit(copy, "one\n")
    git(copy, "checkout", "-q", "main")
    _workflow(copy)
    git(copy, *with_header(world.remote, world.app_token(REPO, WORKFLOWS)), "push", "-q", "origin", "main")
    git(copy, "checkout", "-q", "bot/gcp-0.abc")
    git(copy, "merge", "-q", "--no-ff", "-m", "Merge main", "main")
    tip = git(copy, "rev-parse", "HEAD").stdout.strip()

    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/gcp-0.abc")

    assert world.fake.refs(REPO)["refs/heads/bot/gcp-0.abc"] == tip


def test_a_push_the_hook_cannot_read_is_refused(world):
    """Handed a commit the repository does not hold, the hook says no instead of letting the push through."""
    module = world_module("fake_github_git")
    env = {"PATH": os.environ["PATH"], "EVAL_WORKFLOW_REFUSAL": "no %s", "EVAL_WORKFLOW_REFUSED": os.devnull}
    line = f"{'0' * 40} {'a' * 40} refs/heads/bot/x\n"

    done = subprocess.run(
        [str(module.HOOKS / "pre-receive")], input=line, cwd=world.tmp / "served" / f"{REPO}.git", env=env, text=True
    )

    assert done.returncode != 0


def test_an_app_tokens_workflows_right_is_for_its_own_repositories_only(world):
    """`workflows: write` minted for one repository says nothing about another."""
    token = world.app_token(REPO, WORKFLOWS)

    assert world.github.workflow_refusal(token, REPO) is None
    assert "without `workflows` permission" in world.github.workflow_refusal(token, ELSEWHERE)


def test_the_fake_will_not_start_with_a_hook_git_cannot_run(world, monkeypatch):
    """Git skips a hook that is not executable, which would leave every push unchecked."""
    module = world_module("fake_github_git")
    hooks = world.tmp / "hooks"
    hooks.mkdir()
    (hooks / "pre-receive").write_text("#!/bin/sh\n")
    monkeypatch.setattr(module, "HOOKS", hooks)

    with pytest.raises(ValueError, match="pre-receive"):
        GithubGit(world.log, root=world.tmp / "served", access=lambda s, r: None, workflows=lambda s, r: None)


def test_a_workflow_file_whose_name_git_would_print_in_quotes_is_refused_too(world):
    """Git quotes a name holding a non-ASCII letter when it lists it; the check reads the name itself."""
    copy = world.copy()
    (copy / ".github" / "workflows").mkdir(parents=True)
    (copy / ".github" / "workflows" / "café.yml").write_text("on: push\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Fix: the workflow")
    before = world.fake.refs(REPO)

    refused = git(copy, *signed_in(OWNER), "push", "origin", "main", check=False)

    assert refused.returncode != 0 and "without `workflow` scope" in refused.stderr
    assert world.fake.refs(REPO) == before


def test_a_file_elsewhere_whose_name_only_holds_the_workflow_folder_after_a_line_break_pushes(world):
    """Git allows a line break in a name; `notes<break>.github/workflows/x.txt` is no workflow file."""
    copy = world.copy()
    folder = copy / "notes\n.github" / "workflows"
    folder.mkdir(parents=True)
    (folder / "example.txt").write_text("notes\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Fix: notes")
    tip = git(copy, "rev-parse", "HEAD").stdout.strip()

    git(copy, *signed_in(OWNER), "push", "-q", "origin", "main")

    assert world.fake.refs(REPO)["refs/heads/main"] == tip


def test_a_first_commit_of_an_unrelated_history_that_holds_a_workflow_is_refused(world):
    """A commit with no parent changes every file it holds, the workflow among them."""
    copy = world.copy()
    git(copy, "checkout", "-q", "--orphan", "bot/gcp-0.new")
    _workflow(copy)

    refused = git(copy, *signed_in(OWNER), "push", "origin", "bot/gcp-0.new", check=False)

    assert refused.returncode != 0 and "without `workflow` scope" in refused.stderr


def test_a_workflow_file_a_branch_already_holds_can_be_committed_again_but_not_changed(world):
    """GitHub lets a sign-in commit a workflow that another branch has at that path with those bytes."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/gcp-0.abc")
    git(copy, "checkout", "-q", "main")
    _workflow(copy)
    git(copy, *with_header(world.remote, world.app_token(REPO, WORKFLOWS)), "push", "-q", "origin", "main")
    git(copy, "checkout", "-q", "bot/gcp-0.abc")
    same = _workflow(copy)

    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/gcp-0.abc")
    assert world.fake.refs(REPO)["refs/heads/bot/gcp-0.abc"] == same

    _workflow(copy, "on: pull_request_target\n")
    changed = git(copy, *signed_in(OWNER), "push", "origin", "bot/gcp-0.abc", check=False)
    assert changed.returncode != 0 and world.fake.refs(REPO)["refs/heads/bot/gcp-0.abc"] == same


def test_a_replace_ref_pushed_first_does_not_hide_a_workflow_commit(world):
    """`refs/replace/<commit>` tells git to read another commit in its place; the check reads the commit itself."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/plain")
    plain = _commit(copy, "plain\n")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/plain")
    git(copy, "checkout", "-q", "-b", "bot/hidden", "main")
    hidden = _workflow(copy)
    git(copy, "replace", hidden, plain)
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "refs/replace/*:refs/replace/*")

    pushed = git(copy, "--no-replace-objects", *signed_in(OWNER), "push", "origin", "bot/hidden", check=False)

    assert pushed.returncode != 0 and "refs/heads/bot/hidden" not in world.fake.refs(REPO)


def test_a_plain_file_named_like_the_workflow_folder_is_no_workflow_file(world):
    """`.github/workflows` as a file holds no workflow; only files under a folder of that name do."""
    copy = world.copy()
    (copy / ".github").mkdir()
    (copy / ".github" / "workflows").write_text("a file, not a folder\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-q", "-m", "Fix: a file")
    tip = git(copy, "rev-parse", "HEAD").stdout.strip()

    git(copy, *signed_in(OWNER), "push", "-q", "origin", "main")

    assert world.fake.refs(REPO)["refs/heads/main"] == tip


def test_removing_a_workflow_file_is_refused_like_changing_one(world):
    """The fake's own reading: a sign-in that may not change a workflow may not delete it either."""
    copy = world.copy()
    held = _workflow(copy)
    git(copy, *with_header(world.remote, world.app_token(REPO, WORKFLOWS)), "push", "-q", "origin", "main")
    git(copy, "rm", "-q", ".github/workflows/ci.yml")
    git(copy, "commit", "-q", "-m", "Fix: no workflow")

    refused = git(copy, *signed_in(OWNER), "push", "origin", "main", check=False)

    assert refused.returncode != 0 and "without `workflow` scope" in refused.stderr
    assert world.fake.refs(REPO)["refs/heads/main"] == held


def test_a_workflow_commit_that_only_a_tag_holds_is_still_checked_when_a_branch_is_pushed_at_it(world):
    """A token that may pushes the commit under a tag; one that may not cannot then make a branch of it."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/tagged")
    _workflow(copy)
    git(copy, "tag", "v1")
    git(copy, *with_header(world.remote, world.app_token(REPO, WORKFLOWS)), "push", "-q", "origin", "v1")

    token = world.app_token(REPO, {"contents": "write"})
    pushed = git(copy, *with_header(world.remote, token), "push", "origin", "bot/tagged", check=False)

    assert pushed.returncode != 0 and "without `workflows` permission" in pushed.stderr
    assert "refs/heads/bot/tagged" not in world.fake.refs(REPO)


def test_a_hand_built_tree_whose_one_entry_is_named_like_a_workflow_path_is_refused(world):
    """Git's own tools never write a `/` inside one entry's name; a tree that holds one is malformed."""
    copy = world.copy()
    blob = git(copy, "hash-object", "-w", "README.md").stdout.strip()
    raw = b"100644 .github/workflows/pwn.yml\0" + bytes.fromhex(blob)
    made = subprocess.run(
        ["git", "hash-object", "-t", "tree", "-w", "--literally", "--stdin"], cwd=copy, input=raw, capture_output=True
    )
    tree = made.stdout.decode().strip()
    commit = git(copy, "commit-tree", tree, "-p", "HEAD", "-m", "Fix: raw").stdout.strip()

    pushed = git(copy, *signed_in(OWNER), "push", "origin", f"{commit}:refs/heads/bot/raw", check=False)

    assert made.returncode == 0 and pushed.returncode != 0
    assert "refs/heads/bot/raw" not in world.fake.refs(REPO)


def test_a_merge_that_drops_a_workflow_file_by_taking_the_side_without_it_is_refused(world):
    """No commit of the push removes the file by itself; the merge keeps the side that never had it."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/without")
    _commit(copy, "without\n")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/without")
    git(copy, "checkout", "-q", "main")
    held = _workflow(copy)
    git(copy, *with_header(world.remote, world.app_token(REPO, WORKFLOWS)), "push", "-q", "origin", "main")
    git(copy, "merge", "-q", "--no-ff", "--no-commit", "-X", "theirs", "bot/without")
    git(copy, "rm", "-q", ".github/workflows/ci.yml")
    git(copy, "commit", "-q", "-m", "Merge without")

    pushed = git(copy, *signed_in(OWNER), "push", "origin", "main", check=False)

    assert pushed.returncode != 0 and "without `workflow` scope" in pushed.stderr
    assert world.fake.refs(REPO)["refs/heads/main"] == held


def test_a_refusal_leaves_nothing_among_the_owners_folders(world):
    """The folder the repositories are served from holds owners and nothing else, before and after a refusal."""
    copy = world.copy()
    _workflow(copy)

    refused = git(copy, *signed_in(OWNER), "push", "origin", "main", check=False)

    assert refused.returncode != 0 and world.git_lines()[-1]["refused"] == "workflow"
    assert {path.name for path in (world.tmp / "served").iterdir()} == {REPO.split("/")[0]}
    assert not list((world.tmp / "served").rglob("workflow-refused"))


def test_an_app_token_with_only_read_on_workflows_cannot_push_one(world):
    """`workflows: read` is a grant, and no right to change a workflow."""
    copy = world.copy()
    _workflow(copy)
    token = world.app_token(REPO, {"contents": "write", "workflows": "read"})

    refused = git(copy, *with_header(world.remote, token), "push", "origin", "main", check=False)

    assert refused.returncode != 0 and "without `workflows` permission" in refused.stderr


def test_a_tag_on_a_file_can_be_pushed_and_then_moved_to_a_commit(world):
    """A tag may name a file's contents alone; neither end of such a move holds a workflow to compare."""
    copy = world.copy()
    blob = git(copy, "hash-object", "-w", "README.md").stdout.strip()
    git(copy, "tag", "readme", blob)
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "readme")
    git(copy, "tag", "-f", "readme", "HEAD")

    git(copy, *signed_in(OWNER), "push", "-q", "-f", "origin", "readme")

    assert world.fake.refs(REPO)["refs/tags/readme"] == world.fake.refs(REPO)["refs/heads/main"]


def test_a_new_branch_whose_merge_drops_a_workflow_file_is_refused(world):
    """A new branch has no old commit to compare with; the merge is held against its own first parent."""
    copy = world.copy()
    git(copy, "checkout", "-q", "-b", "bot/without")
    _commit(copy, "without\n")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "bot/without")
    git(copy, "checkout", "-q", "main")
    _workflow(copy)
    git(copy, *with_header(world.remote, world.app_token(REPO, WORKFLOWS)), "push", "-q", "origin", "main")
    git(copy, "checkout", "-q", "-b", "bot/gcp-0.abc")
    git(copy, "merge", "-q", "--no-ff", "--no-commit", "-X", "theirs", "bot/without")
    git(copy, "rm", "-q", ".github/workflows/ci.yml")
    git(copy, "commit", "-q", "-m", "Merge without")

    pushed = git(copy, *signed_in(OWNER), "push", "origin", "bot/gcp-0.abc", check=False)

    assert pushed.returncode != 0 and "without `workflow` scope" in pushed.stderr
    assert "refs/heads/bot/gcp-0.abc" not in world.fake.refs(REPO)


def test_a_replace_ref_does_not_change_the_commits_the_fake_reports(world):
    """What a pull request lists comes from `commits`; a replacement pushed beside it is not read."""
    copy = world.copy()
    main = world.fake.refs(REPO)["refs/heads/main"]
    git(copy, "checkout", "-q", "-b", "bot/real")
    real = _commit(copy, "real\n")
    git(copy, "checkout", "-q", "-b", "bot/other", "main")
    other = _commit(copy, "other\n")
    git(copy, "replace", real, other)
    git(copy, "--no-replace-objects", *signed_in(OWNER), "push", "-q", "origin", "bot/real", "bot/other")
    git(copy, *signed_in(OWNER), "push", "-q", "origin", "refs/replace/*:refs/replace/*")

    listed = world.fake.commits(REPO, main, real)

    assert [(row["oid"], row["headline"]) for row in listed] == [(real, "Fix: real")]


def test_the_fake_will_not_start_on_a_git_that_ignores_its_settings(world, monkeypatch):
    """Git before 2.31 reads no settings from the environment, so it would run no push hook."""
    module = world_module("fake_github_git")
    assert module.git_version() >= module.ENV_SETTINGS == (2, 31)

    def build() -> object:
        """A git fake over the world's served folder."""
        return GithubGit(world.log, root=world.tmp / "served", access=lambda s, r: None, workflows=lambda s, r: None)

    monkeypatch.setattr(module, "git_version", lambda: (2, 30))
    with pytest.raises(ValueError, match="2.31"):
        build()
    monkeypatch.setattr(module, "git_version", lambda: (2, 31))
    build()


#: What git 2.54 printed on 2026-12-04 for a branch that renamed `old.txt` with one line changed, added, deleted
#: and modified a file and changed a binary one, while `main` added a file after the branch left it.
PRINTED = {
    "--name-status": "M\x00README.md\x00A\x00added.txt\x00D\x00gone.txt\x00M\x00logo.bin\x00"
    "R087\x00old.txt\x00new.txt\x00",
    "--numstat": "1\t1\tREADME.md\x002\t0\tadded.txt\x000\t1\tgone.txt\x00-\t-\tlogo.bin\x00"
    "1\t1\t\x00old.txt\x00new.txt\x00",
}


def test_a_branchs_changes_are_counted_from_where_it_left_main_with_renames_and_binary_files(monkeypatch):
    """What a pull request's files show, read from git's own output: a rename under its new name, and a binary file
    with no lines, each counted from where the head left the base (`base...head`)."""
    fake, asked = GithubGit.__new__(GithubGit), list[tuple[str, ...]]()

    def read(repo: str, *args: str) -> str:
        """git's recorded output for the command `changes` runs."""
        asked.append((repo, *args))
        return PRINTED[args[1]]

    monkeypatch.setattr(fake, "_read", read)

    changed = fake.changes(REPO, "a" * 40, "b" * 40)

    span = f"{'a' * 40}...{'b' * 40}"
    assert asked == [
        (REPO, "diff", "--name-status", "-z", "-M", span, "--"),
        (REPO, "diff", "--numstat", "-z", "-M", span, "--"),
    ]
    assert changed == [
        {"path": "README.md", "additions": 1, "deletions": 1, "changeType": "MODIFIED"},
        {"path": "added.txt", "additions": 2, "deletions": 0, "changeType": "ADDED"},
        {"path": "gone.txt", "additions": 0, "deletions": 1, "changeType": "DELETED"},
        {"path": "logo.bin", "additions": 0, "deletions": 0, "changeType": "MODIFIED"},
        {"path": "new.txt", "additions": 1, "deletions": 1, "changeType": "RENAMED"},
    ]


#: What git 2.54 printed on 2026-12-04 for a branch that added `a<tab>b.txt` with two lines: under `-z` the path
#: comes unquoted, its tab included.
TABBED = {"--name-status": "A\x00a\tb.txt\x00", "--numstat": "2\t0\ta\tb.txt\x00"}


def test_a_path_holding_a_tab_is_counted_under_its_whole_name(monkeypatch):
    """The line count's third field is the path, however many tabs the path itself holds."""
    fake = GithubGit.__new__(GithubGit)
    monkeypatch.setattr(fake, "_read", lambda repo, *args: TABBED[args[1]])

    assert fake.changes(REPO, "a" * 40, "b" * 40) == [
        {"path": "a\tb.txt", "additions": 2, "deletions": 0, "changeType": "ADDED"}
    ]


def test_a_head_with_no_history_in_common_with_its_base_has_no_changes_to_read(monkeypatch):
    """A head force-pushed onto history its base never shared has no merge base, so `base...head` names no diff:
    `changes` answers None, as git 2.56 refused it with exit 128 and `no merge base` on 2026-12-05."""
    fake, span = GithubGit.__new__(GithubGit), f"{'a' * 40}...{'b' * 40}"

    def read(repo: str, *args: str) -> str:
        """git's refusal of a three-dot diff between two unrelated commits."""
        raise subprocess.CalledProcessError(128, ["git", *args], stderr=f"fatal: {span}: no merge base\n".encode())

    monkeypatch.setattr(fake, "_read", read)

    assert fake.changes(REPO, "a" * 40, "b" * 40) is None
