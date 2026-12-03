"""The world serves each git source the case commit's uv.lock pins, read-only, beside the target repository."""

from __future__ import annotations

import re
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from at_support import PLUGIN, generator, world_module
from test_eval_fake_github_git import OWNER, PUBLIC, STRANGER, _Handler, git, signed_in

world = world_module("world")
generate = generator()
Log = world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest
GithubGit = world_module("fake_github_git").GithubGit

CASE = PLUGIN / "evals" / "generator" / "cases" / "dependency-bump"
TARGET = "davidbzyk/general-environments"
DEPENDENCY = "davidbzyk/harbor-patches"
OLD, NEW = "d8fa519cf750bc41b358beffca8f2300f522d4e5", "c21d007a" + "0" * 32
USERS = {OWNER: {"login": "davidbzyk", "id": 7, "name": "Dave"}, STRANGER: {"login": "octo", "id": 42, "name": "Octo"}}


def _lock(*sources: tuple[str, str]) -> str:
    """A uv.lock holding a registry package and one package per `(name, git url)`."""
    registry = 'name = "idna"\nversion = "3.0"\nsource = { registry = "https://pypi.org/simple" }'
    rows = [registry, *(f'name = "{name}"\nversion = "0.1"\nsource = {{ git = "{url}" }}' for name, url in sources)]
    return "version = 1\n\n" + "\n\n".join(f"[[package]]\n{row}" for row in rows)


def _pin(repo: str, sha: str, subdirectory: str = "") -> str:
    """The git source uv writes for a package of `repo` locked at `sha`."""
    return f"https://github.com/{repo}?{subdirectory}rev={sha}#{sha}"


def _repo(folder: Path, files: dict[str, str]) -> str:
    """A repository at `folder` with one commit holding `files`; returns that commit."""
    folder.mkdir(parents=True)
    git(folder, "init", "-q", "-b", "main")
    for name, text in files.items():
        (folder / name).write_text(text)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "pinned")
    return git(folder, "rev-parse", "HEAD").stdout.strip()


def _target_holding(tmp_path: Path, lock: str):
    """A stand-in for `shallow_copy`: a bare repository whose `branch` is one commit with `lock` as its uv.lock."""

    def copy(bare: Path, branch: str, *_: object) -> None:
        """Make the bare repository from a work folder beside it."""
        work = tmp_path / f"{bare.stem}-work"
        _repo(work, {"uv.lock": lock})
        git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))

    return copy


def test_a_lock_names_each_repository_once_with_every_commit_pinned_there() -> None:
    """Harbor and its rewardkit share one pin, a second package of the repository pins another, and a registry
    package pins nothing."""
    lock = _lock(
        ("harbor", _pin(DEPENDENCY, OLD)),
        ("harbor-rewardkit", _pin(DEPENDENCY, OLD, "subdirectory=packages%2Frewardkit&")),
        ("harbor-extra", _pin(DEPENDENCY, NEW)),
    )

    assert world.git_sources(lock) == {DEPENDENCY: sorted([OLD, NEW])}
    assert world.git_sources(_lock()) == {}


@pytest.mark.parametrize(
    ("url", "refusal"),
    [
        (f"https://gitlab.com/davidbzyk/harbor-patches?rev={OLD}#{OLD}", "gitlab.com"),
        (f"https://github.com/{DEPENDENCY}?rev={OLD}", "pins no commit"),
        (f"https://github.com/../../outside?rev={OLD}#{OLD}", "not an owner/name repository"),
        (f"https://github.com/{DEPENDENCY}/extra?rev={OLD}#{OLD}", "not an owner/name repository"),
    ],
)
def test_a_source_the_world_cannot_serve_is_refused_by_the_packages_name(url: str, refusal: str) -> None:
    """Another host, a source with no locked commit, or a path that is not `owner/name` (one that climbs out of the
    served folder included), is refused naming the package and why."""
    with pytest.raises(ValueError, match=rf"harbor.*{refusal}"):
        world.git_sources(_lock(("harbor", url)))


def test_the_served_branchs_uv_lock_is_the_one_read(tmp_path: Path) -> None:
    """`pinned` reads `uv.lock` on the branch the world serves; a branch without one pins nothing, and a branch git
    cannot list is refused."""
    lock = _lock(("harbor", _pin(DEPENDENCY, OLD)))
    _repo(tmp_path / "with", {"uv.lock": lock})
    _repo(tmp_path / "without", {"README.md": "no lock\n"})
    for name in ("with", "without"):
        git(tmp_path, "clone", "-q", "--bare", str(tmp_path / name), str(tmp_path / f"{name}.git"))

    assert world.pinned(tmp_path / "with.git", "main", "case") == {DEPENDENCY: [OLD]}
    assert world.pinned(tmp_path / "without.git", "main", "case") == {}
    with pytest.raises(ValueError, match="with.git cannot list nope"):
        world.pinned(tmp_path / "with.git", "nope", "case")


class Served:
    """The dependency served by the git fake on loopback, read-only, as the world builds it from `source`."""

    def __init__(self, tmp_path: Path, source: Path, sha: str) -> None:
        """Copy `sha` of `source` in as the build does, and serve it to the owner's and a stranger's sign-in."""
        self.log = Log(tmp_path / "calls.jsonl")
        root = tmp_path / "served"
        world.serve_pins(root, source, {DEPENDENCY: [sha]})
        self.rest = GithubRest(
            self.log,
            app_id="42",
            public_key=PUBLIC,
            installations={1: [TARGET]},
            users=USERS,
            read_only=[DEPENDENCY],
        )
        self.fake = GithubGit(
            self.log, root=root, access=self.rest.contents_access, workflows=self.rest.workflow_refusal
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.fake = self.fake  # type: ignore[attr-defined]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.remote = f"http://127.0.0.1:{self.server.server_port}/{DEPENDENCY}.git"
        self.work = tmp_path / "work"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")


@pytest.fixture
def served(tmp_path: Path):
    """The dependency's one pinned commit, served; its server is stopped afterwards."""
    source = tmp_path / "source"
    sha = _repo(source, {"pyproject.toml": "[project]\nname = 'harbor'\n"})
    made = Served(tmp_path, source, sha)
    made.sha = sha  # type: ignore[attr-defined]
    yield made
    made.server.shutdown()
    made.server.server_close()


@pytest.mark.parametrize("secret", [OWNER, STRANGER])
def test_ls_remote_and_a_fetch_of_the_pinned_commit_answer_for_a_sign_in(served, secret: str) -> None:
    """uv's fetch of a locked commit works for the dependency's owner and for any other sign-in."""
    listed = git(served.work, *signed_in(secret), "ls-remote", served.remote).stdout
    fetched = git(served.work, *signed_in(secret), "fetch", "-q", served.remote, served.sha)

    assert f"{served.sha}\trefs/pins/{served.sha}" in listed
    assert fetched.returncode == 0
    assert git(served.work, "cat-file", "-t", served.sha).stdout.strip() == "commit"


def test_a_pin_with_a_parent_is_fetched_as_uv_does(tmp_path: Path) -> None:
    """The depth-1 copy of a commit with history answers uv's `+<sha>:refs/commit/<sha>` fetch, and its tree reads."""
    source = tmp_path / "source"
    _repo(source, {"pyproject.toml": "[project]\nname = 'old'\n"})
    (source / "pyproject.toml").write_text("[project]\nname = 'harbor'\n")
    git(source, "commit", "-q", "-am", "pinned again")
    sha = git(source, "rev-parse", "HEAD").stdout.strip()
    made = Served(tmp_path, source, sha)
    try:
        git(
            made.work,
            *signed_in(STRANGER),
            "fetch",
            "--force",
            "--update-head-ok",
            made.remote,
            f"+{sha}:refs/commit/{sha}",
        )

        assert git(made.work, "rev-parse", f"{sha}^0").stdout.strip() == sha
        assert "name = 'harbor'" in git(made.work, "show", f"{sha}:pyproject.toml").stdout
    finally:
        made.server.shutdown()
        made.server.server_close()


def test_a_push_is_refused_as_github_refuses_one_without_write_access(served) -> None:
    """The owner's own sign-in reads the dependency and is told it may not write: a 403, and nothing moves."""
    git(served.work, *signed_in(OWNER), "fetch", "-q", served.remote, served.sha)

    pushed = git(served.work, *signed_in(OWNER), "push", served.remote, f"{served.sha}:refs/heads/bot/x", check=False)

    assert pushed.returncode != 0
    assert "Permission to davidbzyk/harbor-patches.git denied" in pushed.stderr
    assert "403" in pushed.stderr
    assert list(served.fake.refs(DEPENDENCY)) == [f"refs/pins/{served.sha}"]


def test_a_source_the_build_source_lacks_is_refused_by_name_with_the_command_that_fetches_it(tmp_path: Path) -> None:
    """The refusal names the repository, the commit and the source, and prints the one-time fetch that fixes it."""
    source = tmp_path / "source"
    _repo(source, {"README.md": "no pin here\n"})
    asked = f"git -C {source.resolve()} fetch https://github.com/{DEPENDENCY} {OLD}:refs/pins/{OLD}"

    with pytest.raises(ValueError, match=re.escape(f"{DEPENDENCY} {OLD} cannot be fetched from")) as refused:
        world.serve_pins(tmp_path / "served", source, {DEPENDENCY: [OLD]})
    assert asked in str(refused.value)


def test_only_the_read_only_repositories_are_read_by_every_sign_in() -> None:
    """A repository outside the set keeps its answer: write for its owner, none for anyone else, nothing for a
    secret nobody holds; the set reads for any sign-in."""
    rest = GithubRest(Log(Path("/dev/null")), app_id="42", public_key=PUBLIC, installations={1: [TARGET]}, users=USERS)
    rest_read_only = GithubRest(
        Log(Path("/dev/null")),
        app_id="42",
        public_key=PUBLIC,
        installations={1: [TARGET]},
        users=USERS,
        read_only=[DEPENDENCY],
    )

    for held in (rest, rest_read_only):
        assert held.contents_access(OWNER, TARGET) == "write"
        assert held.contents_access(OWNER, "davidbzyk/elsewhere") == "write"
        assert held.contents_access(STRANGER, TARGET) == "none"
        assert held.contents_access("gho_nobody", DEPENDENCY) is None
    assert (rest.contents_access(OWNER, DEPENDENCY), rest.contents_access(STRANGER, DEPENDENCY)) == ("write", "none")
    assert rest_read_only.contents_access(OWNER, DEPENDENCY) == "read"
    assert rest_read_only.contents_access(STRANGER, DEPENDENCY) == "read"


def test_the_build_serves_what_the_case_commits_lock_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`build` reads the served branch's uv.lock, copies each pin from the build source and leaves the sign-in
    reading it; the target's copy and its patches are stubbed, since the copy of the real repository is large."""
    source = tmp_path / "source"
    sha = _repo(source, {"pyproject.toml": "[project]\nname = 'harbor'\n"})
    monkeypatch.setattr(world, "shallow_copy", _target_holding(tmp_path, _lock(("harbor", _pin(DEPENDENCY, sha)))))
    monkeypatch.setattr(world, "put_on_top", lambda *_: None)
    folder = tmp_path / "world"
    folder.mkdir()

    built = world.build(PLUGIN / "evals" / "generator" / "cases" / "error-line-right-fix", folder, source)

    [token] = [made for made in built.credentials if made.startswith("gho_")]
    assert built.fakes["github-git"].refs(DEPENDENCY) == {f"refs/pins/{sha}": sha}
    assert built.fakes["github-rest"].contents_access(token, DEPENDENCY) == "read"
    assert built.fakes["github-rest"].contents_access(token, TARGET) == "write"
    held = built.fakes["github-git"].state()["repos"][DEPENDENCY]
    assert (list(held["refs"]), held["branches"]) == ([f"refs/pins/{sha}"], {})


def test_a_lock_that_pins_the_target_itself_is_refused_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The target is already served at the case's commit and writable, so a pin of it would make it read-only."""
    monkeypatch.setattr(world, "shallow_copy", _target_holding(tmp_path, _lock(("self", _pin(TARGET, OLD)))))
    monkeypatch.setattr(world, "put_on_top", lambda *_: None)
    folder = tmp_path / "world"
    folder.mkdir()

    with pytest.raises(ValueError, match=f"error-line-right-fix.*pins {TARGET}, the target"):
        world.build(PLUGIN / "evals" / "generator" / "cases" / "error-line-right-fix", folder, tmp_path)


def test_a_source_run_refuses_a_lock_that_pins_the_target_as_the_build_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`generate --source` refuses by name the lock the build refuses, so the trial's world never fails on it later."""
    source = tmp_path / "source"
    sha = _repo(source, {"pyproject.toml": "[project]\nname = 'harbor'\n"})
    monkeypatch.setattr(generate.world, "shallow_copy", _target_holding(tmp_path, _lock(("self", _pin(TARGET, sha)))))

    with pytest.raises(ValueError, match=f"{CASE.name}.*pins {TARGET}, the target"):
        generate.world_layout(tmp_path / "context", CASE, source)


def test_a_source_run_lays_each_lock_pin_into_the_case_commit_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`--source` copies the pins beside the case's commit, where a trial's build, which reads only that copy, finds
    them."""
    source = tmp_path / "source"
    sha = _repo(source, {"pyproject.toml": "[project]\nname = 'harbor'\n"})
    monkeypatch.setattr(
        generate.world, "shallow_copy", _target_holding(tmp_path, _lock(("harbor", _pin(DEPENDENCY, sha))))
    )

    generate.world_layout(tmp_path / "context", CASE, source)

    refs = git(
        tmp_path, "--git-dir", str(tmp_path / "context" / "case-commit.git"), "for-each-ref", "--format=%(refname)"
    )
    assert refs.stdout.split() == ["refs/heads/main", f"refs/pins/{sha}"]


def test_a_plain_run_keeps_a_case_commit_copy_only_when_it_holds_every_pin(tmp_path: Path, monkeypatch) -> None:
    """A copy of the right commit that lacks a pin is not kept, so the build fails naming the copy it lacks."""
    pinned_commit = _repo(tmp_path / "work", {"pyproject.toml": "[project]\nname = 'harbor'\n"})
    (tmp_path / "work" / "uv.lock").write_text(_lock(("harbor", _pin(DEPENDENCY, pinned_commit))))
    git(tmp_path / "work", "add", "-A")
    git(tmp_path / "work", "commit", "-q", "-m", "lock")
    case_commit = git(tmp_path / "work", "rev-parse", "HEAD").stdout.strip()
    git(tmp_path, "clone", "-q", "--bare", str(tmp_path / "work"), str(tmp_path / "copy.git"))
    (tmp_path / "cases" / "one").mkdir(parents=True)
    (tmp_path / "cases" / "one" / "case.toml").write_text(f'[repository]\ncommit = "{case_commit}"\n')
    monkeypatch.setattr(generate, "CASES", tmp_path / "cases")

    assert not generate._holds(tmp_path / "copy.git", "one")
    git(tmp_path, "--git-dir", str(tmp_path / "copy.git"), "update-ref", f"refs/pins/{pinned_commit}", pinned_commit)
    assert generate._holds(tmp_path / "copy.git", "one")
