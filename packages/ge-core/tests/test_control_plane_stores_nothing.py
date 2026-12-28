"""SN-U14: the next disk write, temp tree or whole-object read in control-plane
code fails here unless `control_plane_allowlist.toml` names its host and reason."""

from __future__ import annotations

import ast
import re
import tomllib
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.repo_scans import scanned_files

REPO = Path(__file__).resolve().parents[3]
ALLOWLIST = Path(__file__).with_name("control_plane_allowlist.toml")
#: The control-plane roots this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = (
    "services/api/src/ge_api/**/*.py",
    "services/worker/src/ge_worker/**/*.py",
    "packages/ge-core/src/ge_core/**/*.py",
    "packages/ge-cli-core/src/ge_cli_core/**/*.py",
)
# Review (pre-push), shown not a defect: no code is machine-checked, DERIVED included;
# each row's reason is the claim a reviewer reads, as for EH and SCRATCH.
HOSTS = frozenset({"EH", "BH", "DT", "CONFIG", "SCRATCH", "DERIVED", "STREAM"})
GUARDED_ATTRIBUTES = frozenset(
    {
        "bundle_root",
        "artifact_cache_root",
        "runner_work_dir",
        "data_dir",
        "storage_root",
        "cli_home_root",
    }
)
GUARDED_CALLS = frozenset(
    {
        "get_bytes",
        "download_as_bytes",
        "download_to_filename",
        "materialise_bundle",
        "materialise_dir",
        "extract_dir",
        "put_dir",
        "put_dir_layered",
        "put_run_tree",
    }
)
GUARDED_NODE_TYPES = frozenset(
    {ast.Import, ast.ImportFrom, ast.Attribute, ast.Call, ast.Constant}
)
POSSIBLE_ESCAPED_PATH = re.compile(r"""['"](?:\\\r?\n)*/|\\(?:[xuUN]|[0-7])""")


@dataclass(frozen=True, slots=True)
class Site:
    """One guarded use: its module, enclosing function and guarded name."""

    module: str
    function: str
    name: str
    line: int


def _guarded(node: ast.AST) -> str | None:
    """The guarded name *node* uses, or None."""
    if isinstance(node, ast.Import):
        return "tempfile" if any(a.name == "tempfile" for a in node.names) else None
    if isinstance(node, ast.ImportFrom):
        return "tempfile" if node.module == "tempfile" else None
    if isinstance(node, ast.Attribute) and node.attr in GUARDED_ATTRIBUTES:
        return node.attr
    if isinstance(node, ast.Call):
        func = node.func
        name = (
            func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        )
        return name if name in GUARDED_CALLS else None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (
            "/tmp" if node.value == "/tmp" or node.value.startswith("/tmp/") else None
        )
    return None


def sites(source: str, module: str) -> Iterator[Site]:
    """Every guarded use in *source*, with the dotted name of its enclosing def."""
    tree = ast.parse(source)
    if not any(
        type(node) in GUARDED_NODE_TYPES and _guarded(node) is not None
        for node in ast.walk(tree)
    ):
        return

    class Visitor(ast.NodeVisitor):
        """Collect guarded uses while tracking their enclosing definitions."""

        def __init__(self) -> None:
            """Start at module scope."""
            self.scope = ""
            self.found: list[Site] = []

        def visit(self, node: ast.AST) -> None:
            """Inspect a node and traverse its children exactly once."""
            if (
                type(node) in GUARDED_NODE_TYPES
                and (name := _guarded(node)) is not None
            ):
                self.found.append(
                    Site(module, self.scope, name, getattr(node, "lineno", 0))
                )
            previous = self.scope
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.scope = f"{previous}.{node.name}" if previous else node.name
            self.generic_visit(node)
            self.scope = previous

    visitor = Visitor()
    visitor.visit(tree)
    yield from visitor.found


def _allowed(site: Site, entry: dict) -> bool:
    """Whether *entry* covers *site*: same module, name listed, and its function
    (if any) is the site's own or encloses it."""
    function = entry.get("function")
    return (
        entry["module"] == site.module
        and site.name in entry["names"]
        and (
            function is None
            or site.function == function
            or site.function.startswith(f"{function}.")
        )
    )


def unallowed(found: list[Site], entries: list[dict]) -> list[Site]:
    """The sites no entry covers."""
    return [site for site in found if not any(_allowed(site, e) for e in entries)]


def entry_problems(entry: dict, found: list[Site]) -> list[str]:
    """What is wrong with one allowlist row: an unknown host, no reason, or a name
    no site in *found* uses."""
    problems = []
    if entry.get("host") not in HOSTS or not entry.get("reason"):
        problems.append(f"{entry['module']}: host or reason missing")
    for name in entry["names"]:
        narrowed = {**entry, "names": [name]}
        if not any(_allowed(site, narrowed) for site in found):
            problems.append(f"{entry['module']} {entry.get('function', '')} {name}")
    return problems


def _entries() -> list[dict]:
    """The allowlist rows."""
    return tomllib.loads(ALLOWLIST.read_text())["allow"]


def _candidate_source(source: str) -> bool:
    """Retain text that could parse to a guarded name or path."""
    normalized = unicodedata.normalize("NFKC", source)
    return (
        any(
            name in normalized
            for name in GUARDED_ATTRIBUTES | GUARDED_CALLS | {"tempfile", "tmp"}
        )
        or POSSIBLE_ESCAPED_PATH.search(normalized) is not None
    )


def _control_plane_sites() -> list[Site]:
    """Every guarded use under the control-plane roots."""
    found: list[Site] = []
    for path in scanned_files(REPO, SCANS, untracked=True):
        module = str(path.relative_to(REPO))
        source = path.read_text()
        if _candidate_source(source):
            found.extend(sites(source, module))
    return found


@pytest.fixture(scope="module")
def control_plane_sites() -> list[Site]:
    """Scan each control-plane source once for both repository checks."""
    return _control_plane_sites()


def test_control_plane_code_uses_no_guarded_name_outside_its_allowlist(
    control_plane_sites: list[Site],
) -> None:
    """A new temp tree, data-dir path or whole read on the control plane fails."""
    missing = unallowed(control_plane_sites, _entries())

    assert not missing, "\n".join(
        f"{s.module}:{s.line} {s.function or '<module>'} uses {s.name}" for s in missing
    )


def test_every_allowlist_entry_is_still_used_and_names_its_host(
    control_plane_sites: list[Site],
) -> None:
    """A stale entry would quietly admit the next use; every entry must also say
    where it runs and why."""
    problems = [
        problem
        for entry in _entries()
        for problem in entry_problems(entry, control_plane_sites)
    ]

    assert not problems, "stale or incomplete entries:\n" + "\n".join(problems)


def test_no_entry_is_an_open_writer_on_the_host_disk() -> None:
    """`OPEN` marked a control-plane writer still on the VM's data disk; none is left,
    and a new one cannot be parked under that name again."""
    assert "OPEN" not in HOSTS
    assert [e["module"] for e in _entries() if e.get("host") == "OPEN"] == []
    parked = {
        "module": "services/api/src/ge_api/services/new_feature.py",
        "names": ["tempfile"],
        "host": "OPEN",
        "reason": "kept on the data disk for now",
    }
    site = Site(parked["module"], "", "tempfile", 1)
    assert entry_problems(parked, [site]) == [
        f"{parked['module']}: host or reason missing"
    ]


def test_get_bytes_is_allowed_only_in_test_fixtures() -> None:
    """The port has no whole-object read; only the test fixtures may call one."""
    holders = {e["module"] for e in _entries() if "get_bytes" in e["names"]}

    assert holders == {"services/api/src/ge_api/testing.py"}


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("import tempfile\n\ndef f():\n    return tempfile.mkdtemp()\n", "tempfile"),
        (
            "async def f(storage, d):\n    return await storage.get_bytes(d)\n",
            "get_bytes",
        ),
        ("def f(settings):\n    return settings.bundle_root / 'x'\n", "bundle_root"),
        ("SCRATCH = '/tmp/ge'\n", "/tmp"),
    ],
)
def test_the_guard_fails_a_new_control_plane_use(source: str, name: str) -> None:
    """A synthetic control-plane module using a guarded name is reported."""
    module = "services/api/src/ge_api/services/new_feature.py"

    missing = unallowed(list(sites(source, module)), _entries())

    assert [site.name for site in missing] == [name]


def test_an_allowed_function_does_not_admit_its_neighbours() -> None:
    """A per-function entry covers that function only, not the rest of its module."""
    source = (
        "async def prepare_gate_run(storage, d, root):\n"
        "    return await materialise_bundle(storage, d, root)\n\n"
        "async def new_route(storage, d, root):\n"
        "    return await materialise_bundle(storage, d, root)\n"
    )
    module = "services/api/src/ge_api/services/gate.py"

    missing = unallowed(list(sites(source, module)), _entries())

    assert [(s.function, s.name) for s in missing] == [
        ("new_route", "materialise_bundle")
    ]


def test_scanner_reports_nested_scopes_and_encoded_paths() -> None:
    """Record every guarded site with its original scope and line."""
    source = (
        "import tempfile\n"
        "class C:\n"
        "    def f(self):\n"
        "        return self.bundle_root, ('\\x2f' 'tmp')\n"
        "    async def g(self, storage):\n"
        "        return await storage.get_bytes()\n"
    )
    assert [(s.function, s.name, s.line) for s in sites(source, "m.py")] == [
        ("", "tempfile", 1),
        ("C.f", "bundle_root", 4),
        ("C.f", "/tmp", 4),
        ("C.g", "get_bytes", 6),
    ]


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("value = item.𝚋undle_root", "bundle_root"),
        ("value = ('/' 't' 'm' 'p')", "/tmp"),
        (r"value = '\x2f\x74\x6d\x70'", "/tmp"),
        ("value = ('\\\n/' 't' 'm' 'p')", "/tmp"),
    ],
)
def test_prefilter_keeps_nonliteral_guarded_sites(source: str, name: str) -> None:
    """Python normalization and string concatenation cannot hide guarded uses."""
    assert _candidate_source(source)
    assert [site.name for site in sites(source, "m.py")] == [name]


def test_the_batch_host_runnable_admits_tempfile_only_in_its_staging_function() -> None:
    """The row covers `_set_default_parent` only, not the rest of metadata_guard.py."""
    source = (
        "import tempfile\n\n"
        "def _set_default_parent():\n    import tempfile\n\n"
        "def install_guard():\n    import tempfile\n"
    )
    module = "packages/ge-core/src/ge_core/gcp_batch/metadata_guard.py"

    missing = unallowed(list(sites(source, module)), _entries())

    assert [(s.function, s.name) for s in missing] == [
        ("", "tempfile"),
        ("install_guard", "tempfile"),
    ]
