"""No tool, script or operator doc outside the app uses the operating system's temp
folder, unless a row in `control_plane_allowlist.toml` says where that file runs."""

from __future__ import annotations

import ast
import re
import subprocess
import tomllib
from collections.abc import Iterator
from itertools import pairwise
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
CODE_SUFFIXES = frozenset({".sh", ".toml", ".service", ".yml", ".yaml"})
#: JavaScript tooling (build scripts, configs); the web app's own source is not read.
JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"})
WEB_SOURCE = "web/src/"
#: OKF attestation records (`ge-okf attest`), written as prose and never executed.
ATTESTATIONS = "okf/attestations/"
#: `tempfile` calls that pick the OS temp folder unless given `dir=`.
TEMPFILE_CALLS = frozenset(
    {
        "TemporaryDirectory",
        "mkdtemp",
        "mkstemp",
        "NamedTemporaryFile",
        "TemporaryFile",
        "SpooledTemporaryFile",
        "mktemp",
        "gettempdir",
        "gettempdirb",
    }
)
#: `/tmp`, `/var/tmp` or `/private/tmp` as a path, not the tail of a longer one.
TMP_PATH = re.compile(r"(?<![\w.}])/(?:private/|var/)?tmp(?![\w-])")
#: `mktemp` as a word, bare or by path, with its arguments: any position counts as a
#: call unless `NAMED_ONLY` precedes it, so a new form is caught, not missed.
MKTEMP = re.compile(r"(?<![\w.-])(?:[\w./-]*/)?mktemp\b(?![.\w-])([^\n;|&)`]*)")
#: Text before `mktemp` that only names the command: a lookup, or a `for` word list.
NAMED_ONLY = re.compile(
    r"(?:\b(?:command\s+-v|which|type|hash)\s+|\bfor\s+\w+\s+in\b[^;]*)$"
)
#: `$TMPDIR` (or `$TEMP`, `$TMP`) read as a path: the caller's temp folder, which is
#: the OS one by default. All three are reported under the name `TMPDIR`.
TMPDIR_USE = re.compile(r"\$\{?(?:TMPDIR|TEMP|TMP)\b")
#: A redirection and its target, which are not `mktemp` arguments.
REDIRECTION = re.compile(r"\d*[<>]{1,2}&?\s*\S*")
#: A Markdown fence: its run of backticks or tildes, then the rest of the line.
FENCE = re.compile(r"(`{3,}|~{3,})(.*)$")
#: A list item's marker and the space after it; what follows is the item's content.
LIST_ITEM = re.compile(r" *(?:[-*+]|\d+[.)]) +")
#: An empty quoted word, kept through quote removal so `-p ""` reads as no folder.
EMPTY_WORD = "\0"
#: An expansion whose stated default is empty (`${ROOT:-}`), so it may name nothing.
EMPTY_DEFAULT = re.compile(r"\$\{\w+:?-\}")
#: The `>` markers a Markdown blockquote puts before each of its lines.
BLOCKQUOTE = re.compile(r"(?: {0,3}> ?)+")
#: Node's `tmpdir` by name: a call, or the import an alias would hide behind.
JS_TMPDIR = re.compile(r"\btmpdir\b")


def _is_test(path: str) -> bool:
    """Whether *path* is test code, which may name temp folders as data."""
    parts = Path(path).parts
    named = parts[-1].startswith("test_") or ".test." in parts[-1]
    return bool({"tests", "__tests__"} & set(parts)) or named


def _is_test_data(path: str) -> bool:
    """Whether *path* is a fixture a test reads, not a script anyone runs."""
    return _is_test(path) and bool({"data", "fixtures"} & set(Path(path).parts[:-1]))


def kind(path: str, text: str = "") -> str | None:
    """`python`, `js`, `code`, `doc` or None for a tracked path this guard does not
    read; *text* lets a script with no extension be known by its `#!` line."""
    name = Path(path).name
    shell = name.endswith(".sh") or ("." not in name and text.startswith("#!"))
    if path.startswith((*APP_ROOTS, WEB_SOURCE)) or _is_test_data(path):
        return None
    if f"{Path(path).parent}/" == ATTESTATIONS and name.endswith(".yaml"):
        # Prose records of what a reviewer read; YAML here is never run, so naming a
        # path such as /tmp in a finding is not a use of the temp folder.
        return None
    dockerfile = name.startswith("Dockerfile") or name.endswith(".Dockerfile")
    if _is_test(path):
        # A test's shell script or Dockerfile runs commands; its Python names data.
        return "code" if shell or dockerfile else None
    if name.endswith(".md"):
        return "doc"
    if name.endswith(".py"):
        return "python"
    if Path(path).suffix in JS_SUFFIXES:
        return "js"
    is_code = (
        Path(path).suffix in CODE_SUFFIXES
        or name == "Makefile"
        or dockerfile
        or path.startswith(".githooks/")
        or shell
    )
    return "code" if is_code else None


def _without_comment(text: str, marker: str = "#") -> str:
    """*text* up to a trailing comment outside quotes: a `#` that starts a word, or
    JavaScript's `//` anywhere."""
    quote = ""
    for index, char in enumerate(text):
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'`":
            quote = char
        elif text.startswith(marker, index) and (
            marker == "//" or index == 0 or text[index - 1].isspace()
        ):
            return text[:index]
    return text


def _names_a_folder(arguments: str) -> bool:
    """Whether a `mktemp` call says where its file goes: `-p` or `--tmpdir=` with a
    value that is not empty, or a template with a folder in it."""
    arguments = REDIRECTION.sub(" ", _without_comment(arguments))
    for empty in ('""', "''"):
        arguments = arguments.replace(empty, f" {EMPTY_WORD} ")
    words = arguments.replace('"', " ").replace("'", " ").split()
    # An option with an empty value falls back to `$TMPDIR`, then `/tmp`.
    values = [after for word, after in pairwise(words) if word == "-p"]
    values += [w.removeprefix("--tmpdir=") for w in words if w.startswith("--tmpdir=")]
    unset = {"", EMPTY_WORD}
    flagged = any(v not in unset and not EMPTY_DEFAULT.fullmatch(v) for v in values)
    flagged = flagged or any(w.startswith("-p/") for w in words)
    return flagged or any("/" in w for w in words if not w.startswith("-"))


def _runs_folderless_mktemp(line: str, call: re.Match[str]) -> bool:
    """Whether *call* runs `mktemp` with no folder in its own arguments: a `TMPDIR=`
    word before it may be empty, so only `-p`, `--tmpdir=` or a template path count."""
    if NAMED_ONLY.search(line[: call.start()]):
        return False
    return not _names_a_folder(call.group(1))


def _closes(fence: re.Match[str], opener: str) -> bool:
    """Whether *fence* ends the block *opener* began: the same character, at least as
    long, and nothing after it."""
    run = fence.group(1)
    same = run[0] == opener[0] and len(run) >= len(opener)
    return same and not fence.group(2).strip()


def _doc_code_lines(text: str) -> Iterator[tuple[int, str]]:
    """A doc's code, quoted with `>` or not: the lines inside a fence, and those of an
    indented block (four columns past the text around it, after a blank line)."""
    opener = ""  # the fence that opened the block being read, if any
    content = 0  # the column a list item's text starts at; 0 outside a list
    after_blank, in_block = True, False
    for number, raw in enumerate(text.splitlines(), 1):
        # A quoted block's own text is read as if the `>` markers were not there.
        line = BLOCKQUOTE.sub("", raw.expandtabs(4), count=1)
        stripped = line.lstrip()
        fence = FENCE.match(stripped)
        if opener:
            if fence and _closes(fence, opener):
                opener = ""
            else:
                yield number, raw
        elif fence:
            opener, in_block = fence.group(1), False
        elif not stripped:
            after_blank = True
            continue
        else:
            indent = len(line) - len(stripped)
            in_block = (after_blank or in_block) and indent >= content + 4
            item = None if in_block else LIST_ITEM.match(line)
            if in_block:
                yield number, raw
            elif item:
                content = len(item.group(0))
            elif after_blank and indent < content:
                content = 0
        after_blank = False


def _read_lines(text: str, file_kind: str) -> Iterator[tuple[int, str]]:
    """The lines that are instructions: a doc's code blocks, or a code file's lines
    that are not whole-line comments."""
    if file_kind == "doc":
        yield from _doc_code_lines(text)
        return
    for number, line in enumerate(text.splitlines(), 1):
        if not line.lstrip().startswith("//" if file_kind == "js" else "#"):
            yield number, line


def _names_dir(keyword: ast.keyword) -> bool:
    """Whether *keyword* is a `dir=` that names a folder; `dir=None` does not."""
    value = keyword.value
    is_none = isinstance(value, ast.Constant) and value.value is None
    return keyword.arg == "dir" and not is_none


def _folderless_tempfile_calls(text: str) -> list[tuple[int, str]]:
    """Each `tempfile` call in Python source that names no folder with `dir=`."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    # Local name -> the `tempfile` symbol it stands for, and the module's own aliases.
    imported = {
        alias.asname or alias.name: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "tempfile"
        for alias in node.names
    }
    modules = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "tempfile"
    }
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        from_module = (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in modules
        )
        name = (
            func.attr
            if from_module
            else imported.get(func.id)
            if isinstance(func, ast.Name)
            else None
        )
        if name in TEMPFILE_CALLS and not any(map(_names_dir, node.keywords)):
            found.append((node.lineno, "tempfile"))
    return found


def temp_uses(text: str, file_kind: str) -> list[tuple[int, str]]:
    """One `(line, name)` per place *text* names the OS temp folder (`/tmp`, `$TMPDIR`,
    Node's `tmpdir()`) or calls `mktemp` or Python `tempfile` without a folder."""
    found = []
    for number, line in _read_lines(text, file_kind):
        if file_kind != "doc":
            # A doc block's language is unknown, so only code files lose comments.
            line = _without_comment(line, "//" if file_kind == "js" else "#")
        # One entry per occurrence, so a second use on a line a row covers still shows.
        calls = [m for m in MKTEMP.finditer(line) if _runs_folderless_mktemp(line, m)]
        variable = JS_TMPDIR if file_kind == "js" else TMPDIR_USE
        counts = {
            "/tmp": len(TMP_PATH.findall(line)),
            "mktemp": len(calls),
            "tmpdir" if file_kind == "js" else "TMPDIR": len(variable.findall(line)),
        }
        found += [
            (number, name) for name, count in counts.items() for _ in range(count)
        ]
    if file_kind == "python":
        found += _folderless_tempfile_calls(text)
    return sorted(found)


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
        if not (REPO / path).is_file():
            continue
        try:
            text = (REPO / path).read_text()
        except UnicodeDecodeError:
            continue
        file_kind = kind(path, text)
        if file_kind is not None and (found := temp_uses(text, file_kind)):
            uses[path] = found
    return uses


def _rows() -> list[dict]:
    """The allow-list's rows for files outside the app."""
    return tomllib.loads(ALLOWLIST.read_text()).get("outside", [])


def unallowed(uses: dict[str, list[tuple[int, str]]], rows: list[dict]) -> list[str]:
    """One line per file and name whose number of uses differs from its row's `uses`;
    a use with no row counts against zero, so a new or a vanished use both show."""
    found: dict[tuple[str, str], list[int]] = {}
    for path, hits in uses.items():
        for line, name in hits:
            found.setdefault((path, name), []).append(line)
    allowed = {
        (row["path"], name): row["uses"] for row in rows for name in row["names"]
    }
    problems = []
    for key in sorted(set(found) | set(allowed)):
        lines = found.get(key, [])
        if len(lines) != allowed.get(key, 0):
            where = f" (lines {', '.join(map(str, lines))})" if lines else ""
            problems.append(
                f"{key[0]} {key[1]}: found {len(lines)}{where}, "
                f"its row allows {allowed.get(key, 0)}"
            )
    return problems


def test_nothing_outside_the_app_uses_the_os_temp_folder() -> None:
    """A new `/tmp` path, folderless `mktemp` or `tempfile` call in tooling fails, in a
    file with a row as much as in one without; so does a row its file outgrew."""
    problems = unallowed(_repo_uses(), _rows())

    assert not problems, "\n".join(problems)


def test_every_outside_row_says_where_it_runs() -> None:
    """Each row carries the reason its file may use the OS temp folder."""
    unexplained = [row["path"] for row in _rows() if not row.get("reason")]

    assert not unexplained, "rows with no reason: " + ", ".join(unexplained)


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
        ("~~~sh\ncurl -o /tmp/out https://example.test\n~~~\n", "doc", ["/tmp"]),
        ('work="$(mktemp -d "${TMPDIR}/ge.XXXXXX")"\n', "code", ["TMPDIR"]),
        ('work="$(mktemp -p "$TMPDIR")"\n', "code", ["TMPDIR"]),
        ('curl -o "$TMPDIR/out" https://example.test\n', "code", ["TMPDIR"]),
        ('root="${TMPDIR:-${HOME}/.cache/ge}"\n', "code", ["TMPDIR"]),
        ('curl -o "$TEMP/out" https://example.test\n', "code", ["TMPDIR"]),
        ('work="${TMP}/ge"\n', "code", ["TMPDIR"]),
        ('rm -rf -- "${TEMPORAL_TMP}" "$TMP_ROOT"\n', "code", []),
        ('TMPDIR="${HOME}/.cache/ge-gate-tmp" make test\n', "code", []),
        ("Environment=TMPDIR=/var/lib/ge-builder/scratch\n", "code", []),
        ("import tempfile\nname = tempfile.mktemp()\n", "python", ["tempfile"]),
        ("import tempfile\nd = tempfile.mkdtemp(dir=None)\n", "python", ["tempfile"]),
        ("if mktemp -d; then :; fi\n", "code", ["mktemp"]),
        ("while ! mktemp; do :; done\n", "code", ["mktemp"]),
        ("mktemp -d > /opt/ge/result\n", "code", ["mktemp"]),
        ('mktemp -d "/opt/ge/x.XXXXXX" 2>/dev/null\n', "code", []),
        ("````\n```\nmktemp -d\n````\n", "doc", ["mktemp"]),
        ("```\n```bash\nmktemp -d\n```\n", "doc", ["mktemp"]),
        ("~~~\n```\nmktemp -d\n~~~\nmktemp is named in prose\n", "doc", ["mktemp"]),
        ("import tempfile\nroot = tempfile.gettempdirb()\n", "python", ["tempfile"]),
        (
            "import tempfile\nwith tempfile.TemporaryDirectory(prefix='ge-') as d:\n"
            "    pass\n",
            "python",
            ["tempfile"],
        ),
        (
            "from tempfile import mkdtemp\nwork = mkdtemp(prefix='ge-')\n",
            "python",
            ["tempfile"],
        ),
        (
            "import tempfile\nwith tempfile.TemporaryDirectory(dir=root) as d:\n"
            "    pass\n",
            "python",
            [],
        ),
        ("import tempfile as tf\nwork = tf.mkdtemp()\n", "python", ["tempfile"]),
        ("from tempfile import mkdtemp as mk\nwork = mk()\n", "python", ["tempfile"]),
        ("from tempfile import mkdtemp as mk\nwork = mk(dir=root)\n", "python", []),
        ('work="$(command mktemp -d)"\n', "code", ["mktemp"]),
        ("sudo mktemp\n", "code", ["mktemp"]),
        ("env LC_ALL=C mktemp -d\n", "code", ["mktemp"]),
        ("sudo mktemp -d /opt/ge-relay/x.XXXXXX\n", "code", []),
        ("LC_ALL=C mktemp -d\n", "code", ["mktemp"]),
        ("a=$(mktemp -d); b=$(mktemp -d)\n", "code", ["mktemp", "mktemp"]),
        ("cp /tmp/a /tmp/b\n", "code", ["/tmp", "/tmp"]),
        ('cp "$TMPDIR/a" "${TMP}/b"\n', "code", ["TMPDIR", "TMPDIR"]),
        ("f(tmpdir(), tmpdir());\n", "js", ["tmpdir", "tmpdir"]),
        ("/usr/bin/mktemp -d\n", "code", ["mktemp"]),
        ("time mktemp\n", "code", ["mktemp"]),
        ('subprocess.run(["mktemp", "-d"], check=True)\n', "python", ["mktemp"]),
        ("command -v mktemp >/dev/null\n", "code", []),
        ('TMPDIR="${HOME}/.cache/ge" mktemp -d\n', "code", ["mktemp"]),
        ('TMPDIR="" mktemp -d\n', "code", ["mktemp"]),
        ('TMPDIR="${SCRATCH:-}" mktemp -d\n', "code", ["mktemp"]),
        ('rm -rf "${mktemp_dir}" my-mktemp mktemp.log\n', "code", []),
        ("      - run: curl -o /tmp/tool.tgz https://example.test\n", "code", ["/tmp"]),
        ('const root = mkdtempSync(join(tmpdir(), "ge-"));\n', "js", ["tmpdir"]),
        ("// tmpdir() is never used here\n", "js", []),
        ('import { tmpdir as systemTmp } from "node:os";\n', "js", ["tmpdir"]),
        ("const root = os.tmpdir ();\n", "js", ["tmpdir"]),
        ("const tmpdirName = join(home, cacheTmpdir);\n", "js", []),
        ('work="$(mktemp -p "")"\n', "code", ["mktemp"]),
        ("mktemp -p '' ge.XXXXXX\n", "code", ["mktemp"]),
        ('mktemp --tmpdir="" ge.XXXXXX\n', "code", ["mktemp"]),
        ("mktemp --tmpdir= ge.XXXXXX\n", "code", ["mktemp"]),
        ("mktemp -d -p\n", "code", ["mktemp"]),
        ('mktemp -p "${HOME}/.cache/ge" ge.XXXXXX\n', "code", []),
        ("mktemp --tmpdir=/opt/ge ge.XXXXXX\n", "code", []),
        ("Run:\n\n    curl -o /tmp/out https://example.test\n", "doc", ["/tmp"]),
        ("Run:\n\n\tmktemp -d\n\n\tmktemp -d\n", "doc", ["mktemp", "mktemp"]),
        ("Run:\n    mktemp continues the sentence above\n", "doc", []),
        ("- step\n\n    never under `/tmp`, as prose in the item\n", "doc", []),
        ("- step\n\n      curl -o /tmp/out https://example.test\n", "doc", ["/tmp"]),
        ("1. step\n\n   - nested\n\n     prose naming /tmp\n", "doc", []),
        ("- step\n\nBack to prose.\n\n    mktemp -d\n", "doc", ["mktemp"]),
        ('mktemp -p "${SCRATCH:-}" ge.XXXXXX\n', "code", ["mktemp"]),
        ('mktemp -p "${SCRATCH-}" ge.XXXXXX\n', "code", ["mktemp"]),
        ('mktemp --tmpdir="${SCRATCH:-}" ge.XXXXXX\n', "code", ["mktemp"]),
        ('mktemp -p "${SCRATCH:-${HOME}/.cache/ge}" ge.XXXXXX\n', "code", []),
        ("mktemp -d # later copied to ~/.cache/ge\n", "code", ["mktemp"]),
        ('mktemp -d "/opt/ge/x.XXXXXX" # the release folder\n', "code", []),
        ('mktemp -d "${root}/a#b.XXXXXX"\n', "code", []),
        ('mktemp -d "x # not a comment/y.XXXXXX"\n', "code", []),
        ("> ```sh\n> mktemp -d\n> ```\n", "doc", ["mktemp"]),
        ("> Run:\n>\n>     curl -o /tmp/out https://example.test\n", "doc", ["/tmp"]),
        ("> > ```\n> > cp a /tmp/b\n> > ```\n", "doc", ["/tmp"]),
        ("> never under /tmp, as quoted prose\n", "doc", []),
        ("echo ready # never write /tmp\n", "code", []),
        ('cp a "/tmp/b" # stage it\n', "code", ["/tmp"]),
        ('echo "# not a comment /tmp/x"\n', "code", ["/tmp"]),
        ("x = 1  # never under /tmp\n", "python", []),
        ("const ready = true; // never call tmpdir()\n", "js", []),
        ('const u = "https://example.test/x"; const d = tmpdir();\n', "js", ["tmpdir"]),
    ],
)
def test_the_guard_reads_commands_and_not_prose(
    text: str, file_kind: str, names: list[str]
) -> None:
    """Paths and calls in commands are found; comments and a doc's prose are not."""
    assert [name for _, name in temp_uses(text, file_kind)] == names


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("infra/runner-builder/toolchain.Dockerfile", "code"),
        ("images/batch-runner/Dockerfile", "code"),
        ("scripts/suite_lock.py", "python"),
        ("infra/relay/README.md", "doc"),
        ("services/api/src/ge_api/main.py", None),
        ("cli/tests/test_cli.py", None),
        ("web/src/app/page.tsx", None),
        ("infra/control-plane/tests/test_migrate_ge_database.sh", "code"),
        ("cli/example/demo-mcp/tests/test.sh", "code"),
        ("tests/fixtures/task-bundles/q3-ledger-reconcile/tests/test.sh", None),
        ("services/api/tests/data/harbor-dataset-v1/tasks/x/solution/solve.sh", None),
        (".github/workflows/ci.yml", "code"),
        ("web/scripts/extract-trials.mjs", "js"),
        ("web/vitest.config.mts", "js"),
        ("cli/example/demo-mcp/tests/Dockerfile", "code"),
        ("services/api/tests/data/harbor-dataset-v1/tasks/x/tests/Dockerfile", None),
        ("web/tooling/build.cts", "js"),
        ("web/scripts/extract-trials.test.mjs", None),
        ("okf/attestations/2026-10-15-shared-step-regrade-99ad3d.yaml", None),
        ("okf/attestations/hook.sh", "code"),
        ("okf/attestations/notes.md", "doc"),
        ("okf/attestations/archive/hook.yaml", "code"),
    ],
)
def test_the_guard_reads_tools_and_docs_and_leaves_the_app_and_tests(
    path: str, expected: str | None
) -> None:
    """Dockerfiles by either naming, scripts (a test's shell script too), workflows and
    docs are read; the app's source, tests, test data and OKF attestations are not."""
    assert kind(path) == expected


def test_a_script_with_no_extension_is_read_by_its_first_line() -> None:
    """An image's runtime scripts carry no suffix; a data file with none is left."""
    assert kind("images/minimal/runtime/ge-collect", "#!/bin/sh\nset -u\n") == "code"
    assert kind("images/minimal/runtime/ge-collect", "plain data\n") is None
    assert kind("services/api/tests/data/objects/09/6b", "#!/bin/sh\n") is None


def test_a_row_covers_a_counted_number_of_uses_and_no_more() -> None:
    """A second use in a file that already has a row is reported, as is a use with no
    row and a row whose file no longer has the use."""
    rows = [
        {"path": "infra/boot.sh", "names": ["mktemp"], "uses": 1, "reason": "x"},
        {"path": "scripts/gone.sh", "names": ["mktemp"], "uses": 1, "reason": "x"},
    ]
    uses = {
        "infra/boot.sh": [(3, "mktemp"), (9, "mktemp")],
        "scripts/new.sh": [(4, "/tmp")],
    }

    assert unallowed(uses, rows) == [
        "infra/boot.sh mktemp: found 2 (lines 3, 9), its row allows 1",
        "scripts/gone.sh mktemp: found 0, its row allows 1",
        "scripts/new.sh /tmp: found 1 (lines 4), its row allows 0",
    ]
    assert unallowed({"infra/boot.sh": [(3, "mktemp")]}, rows[:1]) == []
