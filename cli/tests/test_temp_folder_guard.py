"""No tool, script or operator doc outside the app uses the operating system's temp
folder, unless a row in `control_plane_allowlist.toml` says where that file runs."""

from __future__ import annotations

import re
import subprocess
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ALLOWLIST = REPO / "packages" / "ge-core" / "tests" / "control_plane_allowlist.toml"
#: The app's own roots: `test_control_plane_stores_nothing.py` guards those by AST.
APP_ROOTS = (
    "services/api/src/ge_api/",
    "services/worker/src/ge_worker/",
    "packages/ge-core/src/ge_core/",
)
CODE_SUFFIXES = frozenset({".py", ".sh", ".toml", ".service"})
#: `/tmp`, `/var/tmp` or `/private/tmp` as a path, not the tail of a longer one.
TMP_PATH = re.compile(r"(?<![\w.}])/(?:private/|var/)?tmp(?![\w-])")
#: `mktemp` where a command starts, with its arguments.
MKTEMP = re.compile(r"(?:^|[;&|(`=]|\$\()\s*mktemp\b([^\n;|&)`]*)")


def _is_test(path: str) -> bool:
    """Whether *path* is test code, which may name temp folders as data."""
    parts = Path(path).parts
    return bool({"tests", "__tests__"} & set(parts)) or parts[-1].startswith("test_")


def kind(path: str) -> str | None:
    """`code`, `doc` or None for a tracked path this guard does not read."""
    name = Path(path).name
    if path.startswith(APP_ROOTS) or _is_test(path):
        return None
    if name.endswith(".md"):
        return "doc"
    is_code = (
        Path(path).suffix in CODE_SUFFIXES
        or name == "Makefile"
        or name.startswith("Dockerfile")
        or path.startswith(".githooks/")
    )
    return "code" if is_code else None


def _names_a_folder(arguments: str) -> bool:
    """Whether a `mktemp` call says where its file goes: `-p`, `--tmpdir=` or a
    template with a folder in it."""
    words = arguments.replace('"', " ").replace("'", " ").split()
    flagged = any(w == "-p" or w.startswith(("--tmpdir=", "-p/")) for w in words)
    return flagged or any("/" in w for w in words if not w.startswith("-"))


def _read_lines(text: str, file_kind: str) -> Iterator[tuple[int, str]]:
    """The lines that are instructions: a doc's fenced code blocks, or a code file's
    lines that are not whole-line comments."""
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if file_kind == "doc":
            if stripped.startswith("```"):
                fenced = not fenced
            elif fenced:
                yield number, line
        elif not stripped.startswith("#"):
            yield number, line


def temp_uses(text: str, file_kind: str) -> list[tuple[int, str]]:
    """Each `(line, name)` where *text* names the OS temp folder (`/tmp`) or calls
    `mktemp` without a folder (`mktemp`)."""
    found = []
    for number, line in _read_lines(text, file_kind):
        if TMP_PATH.search(line):
            found.append((number, "/tmp"))
        if any(not _names_a_folder(m.group(1)) for m in MKTEMP.finditer(line)):
            found.append((number, "mktemp"))
    return found


def _tracked() -> list[str]:
    """Every tracked path."""
    listed = subprocess.run(
        ["git", "ls-files"], cwd=REPO, capture_output=True, check=True, text=True
    )
    return listed.stdout.splitlines()


def _repo_uses() -> dict[str, list[tuple[int, str]]]:
    """Temp-folder uses by tracked path, for the files this guard reads."""
    uses = {}
    for path in _tracked():
        file_kind = kind(path)
        if file_kind is None or not (REPO / path).is_file():
            continue
        try:
            text = (REPO / path).read_text()
        except UnicodeDecodeError:
            continue
        if found := temp_uses(text, file_kind):
            uses[path] = found
    return uses


def _rows() -> list[dict]:
    """The allow-list's rows for files outside the app."""
    return tomllib.loads(ALLOWLIST.read_text()).get("outside", [])


def unallowed(uses: dict[str, list[tuple[int, str]]], rows: list[dict]) -> list[str]:
    """`path:line name` for each use no row covers."""
    allowed = {(row["path"], name) for row in rows for name in row["names"]}
    return [
        f"{path}:{line} {name}"
        for path, found in sorted(uses.items())
        for line, name in found
        if (path, name) not in allowed
    ]


def test_nothing_outside_the_app_uses_the_os_temp_folder() -> None:
    """A new `/tmp` path or folderless `mktemp` in tooling or a doc's commands fails."""
    missing = unallowed(_repo_uses(), _rows())

    assert not missing, "\n".join(missing)


def test_every_outside_row_still_matches_and_says_where_it_runs() -> None:
    """A stale row would quietly admit the next use; each row also needs a reason."""
    uses = _repo_uses()
    problems = []
    for row in _rows():
        if not row.get("reason"):
            problems.append(f"{row['path']}: reason missing")
        present = {name for _, name in uses.get(row["path"], [])}
        problems += [
            f"{row['path']} {name}" for name in row["names"] if name not in present
        ]

    assert not problems, "stale or incomplete rows:\n" + "\n".join(problems)


@pytest.mark.parametrize(
    ("text", "file_kind", "names"),
    [
        ('work="$(mktemp -d)"\n', "code", ["mktemp"]),
        ('work="$(mktemp -d "${dest}/x.XXXXXX")"\n', "code", []),
        ("work=$(mktemp -p /opt/ge-relay)\n", "code", []),
        ("for command_name in diff mktemp psql; do :; done\n", "code", []),
        ('root="${SOCKET_ROOT:-/tmp/ge-sql}"\n', "code", ["/tmp"]),
        ('LOCK_DIRECTORY = "/tmp"\n', "code", ["/tmp"]),
        ("# Short and outside /tmp: libpq caps socket paths.\n", "code", []),
        ('scratch="${HOME}/.cache/ge/tmp"\n', "code", []),
        ("Working files never go under `/tmp`.\n", "doc", []),
        ("```bash\ncurl -o /tmp/out https://example.test\n```\n", "doc", ["/tmp"]),
    ],
)
def test_the_guard_reads_commands_and_not_prose(
    text: str, file_kind: str, names: list[str]
) -> None:
    """Paths and calls in commands are found; comments and a doc's prose are not."""
    assert [name for _, name in temp_uses(text, file_kind)] == names


def test_a_row_for_a_file_that_no_longer_uses_it_is_reported() -> None:
    """The stale-row check names a row whose file has no such use."""
    rows = [{"path": "scripts/gone.sh", "names": ["mktemp"], "reason": "x"}]

    assert unallowed({"scripts/new.sh": [(3, "mktemp")]}, rows) == [
        "scripts/new.sh:3 mktemp"
    ]
