"""The `SCANS` grammar a repository-scanning guard and the pre-push selector share."""

import ast
import json
import subprocess
from pathlib import Path

import pytest

from ge_okf.impact import _matches
from scripts import repo_scans
from scripts.repo_scans import (
    declared_scans,
    patterns,
    scan_matches,
    scanned_blobs,
    scanned_files,
    scans_undeclared,
    walked_files,
)

ROOT = Path(__file__).resolve().parents[2]
#: The guards that build cases at import, so list their files with no process.
WALKING_GUARDS = (
    "services/api/tests/test_member_lock_writers.py",
    "services/api/tests/test_migration_dml_guard.py",
)


@pytest.mark.parametrize(
    ("scans", "path", "selected"),
    [
        # Bracket classes, ranges and negated classes match one character.
        (("env-[12].toml",), "env-1.toml", True),
        (("env-[12].toml",), "env-3.toml", False),
        (("v[0-9].txt",), "v7.txt", True),
        (("[!a-z]x",), "Ax", True),
        (("[!a-z]x",), "ax", False),
        # An unclosed `[` is a literal character, as `fnmatch` takes it.
        (("a[b",), "a[b", True),
        (("a[b",), "ab", False),
        # `*` and `?` stay inside one segment.
        (("docs/*.md",), "docs/a.md", True),
        (("docs/*.md",), "docs/sub/a.md", False),
        (("*",), "a/b", False),
        (("a?c",), "a/c", False),
        # `**` spans zero or more segments at the start and middle.
        (("**/Dockerfile",), "Dockerfile", True),
        (("**/Dockerfile",), "images/web/Dockerfile", True),
        (("a/**/b",), "a/b", True),
        (("a/**/b",), "a/x/y/b", True),
        (("a/**/b",), "a/x/c", False),
        # A trailing `**` holds everything below, never the folder itself.
        (("docs/**",), "docs/a", True),
        (("docs/**",), "docs/a/b", True),
        (("docs/**",), "docs", False),
        (("docs/**",), "docsx/a", False),
        # Case matters.
        (("Makefile",), "makefile", False),
        # The last matching pattern decides, a repeated positive included.
        (("docs/**", "!docs/private/**"), "docs/private/x", False),
        (("docs/**", "!docs/private/**"), "docs/public/x", True),
        (("docs/**", "!docs/**", "docs/**"), "docs/a", True),
        (("!docs/a", "docs/**"), "docs/a", True),
        ((), "docs/a", False),
    ],
)
def test_scan_matches_follows_the_grammar(scans, path, selected) -> None:
    """Each documented rule of the grammar, one path at a time."""
    assert scan_matches(scans, path) is selected


def _module(source: str) -> ast.Module:
    """Parse *source* as a guard module."""
    return ast.parse(source)


@pytest.mark.parametrize(
    ("source", "groups"),
    [
        ('SCANS = ("a/**", "!a/b")\n', (("a/**", "!a/b"),)),
        ('SCANS: tuple[str, ...] = ("x",)\n', (("x",),)),
        (
            'SCANS = {"locks": ("**/uv.lock",), "images": ("**/Dockerfile",)}\n',
            (("**/uv.lock",), ("**/Dockerfile",)),
        ),
        ('SCANS = ("old",)\nSCANS = ("new",)\n', (("new",),)),
        # A JSON source, named or alone, is one group.
        (
            'SCANS = {"flow": {"json": "p.json", "key": "required"}, "d": ("d/*",)}\n',
            ({"json": "p.json", "key": "required"}, ("d/*",)),
        ),
        (
            'SCANS = {"json": "p.json", "key": "required"}\n',
            ({"json": "p.json", "key": "required"},),
        ),
        ('SCANS = {"flow": {"json": "p.json"}}\n', None),
        # An empty literal selects nothing, so it is outside the grammar.
        ("SCANS = ()\n", None),
        ("SCANS = {}\n", None),
        ('SCANS = {"a": ()}\n', None),
        ("SCANS = 1\n", None),
        # Not a literal, a list, or not top level: undeclared.
        ("SCANS = tuple(ROOTS)\n", None),
        ('SCANS = ["a"]\n', None),
        ('def f():\n    SCANS = ("a",)\n', None),
        ("ROOT = 1\n", None),
    ],
)
def test_declared_scans_reads_only_a_top_level_literal(source, groups) -> None:
    """A tuple or a dict of tuples is read; anything else counts as undeclared."""
    assert declared_scans(_module(source)) == groups


@pytest.mark.parametrize(
    "source",
    [
        "ROOT = Path(__file__).parents[2]\nfiles = list(ROOT.rglob('*.py'))\n",
        "REPO = Path(__file__).parents[2]\nfiles = (REPO / 'x').glob('*')\n",
        "files = Path.cwd().rglob('*.py')\n",
        "import os\nfiles = os.walk('.')\n",
        "files = Path(ge_api.__file__).parent.rglob('*.py')\n",
        "listing = ['git', 'ls-files', '-z']\n",
        "ROOT = Path(__file__).resolve().parent.parent\nfiles = ROOT.glob('*')\n",
        "import os\nfiles = os.walk(os.path.dirname(os.path.dirname(__file__)))\n",
        # A helper's parameter bound by the module's own call.
        "ROOT = Path(__file__).parents[1]\n"
        "def names(root):\n    return list(root.rglob('*'))\n"
        "def test():\n    names(ROOT)\n",
        # A keyword-only default, and a keyword-only argument at the call.
        "ROOT = Path(__file__).parents[2]\n"
        "def scan(*, root=ROOT / 'docs'):\n    return list(root.rglob('*.md'))\n",
        "ROOT = Path(__file__).parents[2]\n"
        "def scan(*, root):\n    return list(root.rglob('*.md'))\n"
        "def test():\n    scan(root=ROOT / 'okf')\n",
        # A root bound only in one branch still counts.
        "ROOT = Path(__file__).parents[2]\nbase = Path('x')\n"
        "if FLAG:\n    base = ROOT / 'packages'\nfiles = base.rglob('*.py')\n",
        # A Git listing whose pathspec is only known at run time.
        "def test(directory):\n"
        "    subprocess.run(['git', 'ls-files', '--', directory], cwd=ROOT)\n",
        # An empty `SCANS` declares nothing, so its listing is still flagged.
        "SCANS = ()\nREPO = Path(__file__).parents[2]\n"
        "files = scanned_blobs(REPO, SCANS)\n",
        # A non-literal `SCANS` still counts as a scan through the helper.
        "SCANS = tuple(ROOTS)\nREPO = Path(__file__).parents[2]\n"
        "files = scanned_files(REPO, SCANS, untracked=True)\n",
    ],
)
def test_an_undeclared_repository_scan_is_flagged(source) -> None:
    """A folder listing rooted at the repository, with no `SCANS`, is flagged."""
    assert scans_undeclared(_module(source))


@pytest.mark.parametrize(
    "source",
    [
        "def test(tmp_path):\n    files = list(tmp_path.rglob('*'))\n",
        "files = (Path(ensurepip.__file__).parent / 'x').glob('*.whl')\n",
        "files = Path.home().rglob('*')\n",
        # The test's own folder holds its fixtures, which it names.
        "DATA = Path(__file__).resolve().parent / 'data'\nfiles = DATA.rglob('*')\n",
        "import os\nfiles = os.listdir(os.path.dirname(__file__))\n",
        'SCANS = ("**",)\nREPO = Path(__file__).parents[2]\n'
        "files = scanned_files(REPO, SCANS, untracked=False)\n",
    ],
)
def test_a_declared_or_non_repository_scan_is_not_flagged(source) -> None:
    """A `tmp_path`, stdlib, home or own-folder scan, or a declared one, is not
    flagged."""
    assert not scans_undeclared(_module(source))


def _git(repo: Path, *args: str) -> None:
    """Run git in *repo* as a throwaway committer."""
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A checkout with tracked, untracked, ignored and deleted files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in ("b/kept.py", "a/kept.py", "a/gone.py", ".gitignore"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("ignored.py\n" if name == ".gitignore" else "")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "files")
    (repo / "a/gone.py").unlink()
    (repo / "a/new.py").write_text("")
    (repo / "ignored.py").write_text("")
    return repo


def test_scanned_files_lists_what_git_lists(checkout: Path) -> None:
    """Tracked files that exist, sorted; *untracked* adds unignored new files only."""
    scans = ("**/*.py",)
    tracked = scanned_files(checkout, scans, untracked=False)
    assert tracked == [checkout / "a/kept.py", checkout / "b/kept.py"]
    with_new = scanned_files(checkout, scans, untracked=True)
    assert with_new == [checkout / "a/kept.py", checkout / "a/new.py", tracked[1]]
    assert scanned_files(checkout, ("a/**", "!a/kept.py"), untracked=True) == [
        checkout / "a/new.py"
    ]


def test_a_tracked_link_to_a_folder_is_listed(checkout: Path) -> None:
    """Git tracks a link as one entry, so a guard that no link is tracked sees it."""
    (checkout / "x").mkdir()
    (checkout / "x/link").symlink_to("../a")
    _git(checkout, "add", "x/link")
    expected = [checkout / "x/link"]
    assert scanned_files(checkout, ("x/*",), untracked=False) == expected
    assert walked_files(checkout, ("x/*",)) == expected


def test_scanned_blobs_reads_modes_and_shas_from_the_index(checkout: Path) -> None:
    """Tracked files on disk with Git's recorded mode and blob sha; no new file."""
    (checkout / "a/kept.py").chmod(0o755)
    _git(checkout, "add", "a/kept.py")
    assert scanned_blobs(checkout, ("a/*.py",)) == {
        checkout / "a/kept.py": ("100755", "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391")
    }


def test_scanned_files_raises_off_a_checkout_root(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside Git, or below a checkout's root, the scan raises instead of answering
    an empty list a guard would pass on."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        scanned_files(outside, ("**",), untracked=True)
    with pytest.raises(RuntimeError, match="not a Git checkout's root"):
        scanned_files(checkout / "a", ("**",), untracked=True)


def test_scanned_files_raises_when_git_fails(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing `git ls-files` raises rather than listing nothing."""
    real = subprocess.run

    def run(command, *args, **kwargs):
        """Fail the listing; answer any other Git call for real."""
        if "ls-files" in command:
            raise subprocess.CalledProcessError(128, command)
        return real(command, *args, **kwargs)

    monkeypatch.setattr(repo_scans.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        scanned_files(checkout, ("**",), untracked=False)


def test_scanned_files_reads_past_a_hook_exported_index(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GIT_DIR or GIT_INDEX_FILE a hook exports names another repository or an empty
    index; the scan still lists *repo*'s own files."""
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "no-repository"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "empty-index"))
    assert scanned_files(checkout, ("**/*.py",), untracked=False) == [
        checkout / "a/kept.py",
        checkout / "b/kept.py",
    ]


def test_walked_files_lists_what_the_scans_select(tmp_path: Path) -> None:
    """Each positive pattern's literal folder is walked and the matcher decides."""
    for name in ("a/x.py", "a/sub/y.py", "a/sub/skip/z.py", "a/n.txt", "b/w.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    scans = ("a/**/*.py", "!a/sub/skip/**")
    walked = walked_files(tmp_path, scans)
    assert walked == [tmp_path / "a/sub/y.py", tmp_path / "a/x.py"]


@pytest.mark.parametrize("pattern", ["**/*.py", "*.py", "Makefile", "a*/x.py"])
def test_walked_files_refuses_a_pattern_with_no_literal_folder(
    tmp_path: Path, pattern: str
) -> None:
    """A pattern with no folder to start from raises instead of walking everything."""
    with pytest.raises(ValueError, match="names no literal folder"):
        walked_files(tmp_path, ("a/*.py", pattern))


def test_walked_files_agrees_with_git_for_every_walking_guard() -> None:
    """On this checkout, each walking guard's walk lists what Git would."""
    for guard in WALKING_GUARDS:
        groups = declared_scans(ast.parse((ROOT / guard).read_text()))
        assert groups, guard
        for group in groups:
            assert isinstance(group, tuple), guard
            walked = walked_files(ROOT, group)
            assert walked, (guard, group)
            assert walked == scanned_files(ROOT, group, untracked=True), (guard, group)


def test_a_json_source_lists_the_files_its_globs_select(checkout: Path) -> None:
    """The globs under the source's key are the group's patterns."""
    (checkout / "policy.json").write_text(json.dumps({"required": ["a/*.py"]}))
    source = {"json": "policy.json", "key": "required"}
    assert patterns(checkout, source) == ["a/*.py"]
    assert scanned_files(checkout, source, untracked=True) == [
        checkout / "a/kept.py",
        checkout / "a/new.py",
    ]


@pytest.mark.parametrize(
    ("policy", "fault"),
    [
        (None, FileNotFoundError),
        ({"optional": ["a/*.py"]}, KeyError),
        ({"required": "a/*.py"}, ValueError),
        ({"required": ["a/*.py", 1]}, ValueError),
        ({"required": {"a/*.py": True}}, ValueError),
    ],
)
def test_a_missing_or_malformed_json_source_raises(
    checkout: Path, policy: dict | None, fault: type[Exception]
) -> None:
    """A missing file or key, or a value that is not a list of strings, raises rather
    than scanning nothing."""
    if policy is not None:
        (checkout / "policy.json").write_text(json.dumps(policy))
    source = {"json": "policy.json", "key": "required"}
    with pytest.raises(fault):
        scanned_files(checkout, source, untracked=True)


def test_the_coverage_policy_matches_as_the_scans_do() -> None:
    """The OKF policy's matcher and this one agree on every required glob, for every
    tracked file under the glob's literal folder."""
    globs = patterns(ROOT, {"json": "okf/coverage-policy.json", "key": "required"})
    folders = {glob: glob.split("*", 1)[0].rpartition("/")[0] for glob in globs}
    listed = repo_scans._git(ROOT, "ls-files", "-z", "--", *set(folders.values()))
    tracked = listed.decode().split("\0")
    checked = 0
    for glob, folder in folders.items():
        for path in (path for path in tracked if path.startswith(f"{folder}/")):
            assert scan_matches((glob,), path) is _matches(path, glob), (glob, path)
            checked += _matches(path, glob)
    assert checked
