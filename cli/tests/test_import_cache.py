"""Persisted import extraction preserves parser results across fresh processes."""

import ast
import json
import stat
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Never

import pytest

from scripts import run_touched_tests as gate
from scripts.import_cache import ImportCache, cached_imports

PROBE = """
import ast, json, sys
from pathlib import Path
from scripts import run_touched_tests as gate
from scripts.import_cache import ImportCache, cached_imports
path, source, package, fingerprint, runtime = sys.argv[1:]
if runtime:
    sys.version = runtime
original = ast.parse
calls = []
def parse(*args, **kwargs):
    'Count real parser calls.'
    calls.append(1)
    return original(*args, **kwargs)
ast.parse = parse
gate._imported.cache_clear()
with ImportCache(Path(path), fingerprint.encode()):
    names = cached_imports(source, package, gate._imported)
print(json.dumps({'names': sorted(names), 'parses': len(calls)}))
"""

SELECTOR_PROBE = """
import ast, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts import run_touched_tests as gate
watched = {Path(path).read_text() for path in (
    'cli/src/ge_fixture/target.py', 'cli/src/ge_fixture/dependency.py',
    'cli/tests/test_target.py',
)}
original = ast.parse
calls = []
def parse(source, *args, **kwargs):
    'Count fixture import extraction without the separate launcher-payload scan.'
    if source in watched:
        calls.append(source)
    return original(source, *args, **kwargs)
ast.parse = parse
selection = gate.touched_surfaces(['cli/src/ge_fixture/target.py'])
print(json.dumps({'selection': selection, 'parses': len(calls)}))
"""


def _probe(
    path: Path,
    source: str = "from . import alpha\n",
    package: str = "pkg",
    fingerprint: str = "rules-v1",
    runtime: str = "",
) -> dict[str, object]:
    """Count real parser calls in a fresh interpreter using an isolated cache."""
    result = subprocess.run(
        [sys.executable, "-c", PROBE, str(path), source, package, fingerprint, runtime],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_fresh_process_reuses_exact_import_results(tmp_path: Path) -> None:
    """A second process resolves imports without parsing unchanged source again."""
    path = tmp_path / "imports.json"
    assert _probe(path) == {"names": ["pkg", "pkg.alpha"], "parses": 1}
    assert _probe(path) == {"names": ["pkg", "pkg.alpha"], "parses": 0}


def test_cache_hit_only_scope_preserves_unused_entries_without_rewriting(
    tmp_path: Path,
) -> None:
    """A narrow warm scan preserves the broader scan's entries for its next use."""
    path = tmp_path / "imports.json"
    calls: list[str] = []

    def parse(source: str, package: str) -> frozenset[str]:
        """Count parser calls independently of the process memoization."""
        calls.append(source)
        return gate._imported(source, package)

    def select(names: tuple[str, ...]) -> None:
        """Simulate successive fresh selections over a shared persistent cache."""
        gate._imported.cache_clear()
        with ImportCache(path, b"rules-v1"):
            for name in names:
                assert cached_imports(f"from . import {name}\n", "pkg", parse) == {
                    "pkg",
                    f"pkg.{name}",
                }

    select(("alpha", "beta"))
    original = path.read_bytes()
    modified = path.stat().st_mtime_ns
    assert len(calls) == 2
    select(("alpha",))
    assert path.read_bytes() == original
    assert path.stat().st_mtime_ns == modified
    select(("alpha", "beta"))
    assert len(calls) == 2
    assert path.read_bytes() == original
    assert path.stat().st_mtime_ns == modified


@pytest.mark.parametrize("corrupt_used_entry", [False, True])
def test_new_or_malformed_entry_replaces_unused_history(
    tmp_path: Path, corrupt_used_entry: bool
) -> None:
    """Actual cache updates retain only the current scope, never historical keys."""
    path = tmp_path / "imports.json"
    with ImportCache(path, b"rules-v1"):
        for name in ("alpha", "beta"):
            cached_imports(f"from . import {name}\n", "pkg", gate._imported)
    payload = json.loads(path.read_text())
    if corrupt_used_entry:
        payload["entries"] = dict.fromkeys(payload["entries"], 7)
        path.write_text(json.dumps(payload))
    name = "alpha" if corrupt_used_entry else "gamma"
    assert _probe(path, source=f"from . import {name}\n") == {
        "names": ["pkg", f"pkg.{name}"],
        "parses": 1,
    }
    entries = json.loads(path.read_text())["entries"]
    assert len(entries) == 1
    assert next(iter(entries.values())) == ["pkg", f"pkg.{name}"]


@pytest.mark.parametrize(
    ("changed", "names"),
    [
        ({"source": "from . import beta\n"}, ["pkg", "pkg.beta"]),
        ({"package": "other"}, ["other", "other.alpha"]),
        ({"fingerprint": "rules-v2"}, ["pkg", "pkg.alpha"]),
        ({"runtime": "different-python-version"}, ["pkg", "pkg.alpha"]),
    ],
)
def test_every_extraction_input_invalidates_persisted_results(
    tmp_path: Path, changed: dict[str, str], names: list[str]
) -> None:
    """Source, package, extractor, and Python edits parse anew."""
    path = tmp_path / "imports.json"
    assert _probe(path)["parses"] == 1
    assert _probe(path)["parses"] == 0
    assert _probe(path, **changed) == {"names": names, "parses": 1}
    assert _probe(path, **changed) == {"names": names, "parses": 0}


@pytest.mark.parametrize(
    "contents",
    [
        "{",
        "[]",
        '{"version":1,"entries":[]}',
        pytest.param("[" * 1200 + "]" * 1200, id="nested-array"),
        pytest.param("[" * 10000 + "]" * 10000, id="parser-depth-limit"),
    ],
)
def test_malformed_cache_falls_back_to_real_parser(
    tmp_path: Path, contents: str
) -> None:
    """Unreadable cache data cannot become an empty dependency result."""
    path = tmp_path / "imports.json"
    path.write_text(contents)
    assert _probe(path) == {"names": ["pkg", "pkg.alpha"], "parses": 1}
    assert _probe(path)["parses"] == 0


@pytest.mark.parametrize("invalid", [[17], "pkg.alpha", None, {"pkg.alpha": True}])
def test_malformed_matching_entry_falls_back_to_real_parser(
    tmp_path: Path, invalid: object
) -> None:
    """Only a list containing strings can supply persisted import names."""
    path = tmp_path / "imports.json"
    _probe(path)
    payload = json.loads(path.read_text())
    key = next(iter(payload["entries"]))
    payload["entries"][key] = invalid
    path.write_text(json.dumps(payload))
    assert _probe(path) == {"names": ["pkg", "pkg.alpha"], "parses": 1}


def test_unreadable_cache_and_failed_replacement_preserve_results(
    tmp_path: Path,
) -> None:
    """A directory at the cache path preserves imports without cache writes."""
    path = tmp_path / "imports.json"
    path.mkdir()
    assert _probe(path) == {"names": ["pkg", "pkg.alpha"], "parses": 1}
    assert path.is_dir()


def test_cache_write_failure_never_fails_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Denied cache writes preserve the parser's dependency result."""
    path = tmp_path / "imports.json"

    def denied(_source: Path, _destination: Path) -> None:
        """Model a filesystem refusing publication after writing the temporary file."""
        raise PermissionError("cache is read-only")

    monkeypatch.setattr(Path, "replace", denied)
    with ImportCache(path, b"rules"):
        assert cached_imports("import example\n", "", gate._imported) == frozenset(
            {"example"}
        )
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_cache_scope_does_not_leak_into_standalone_extraction(tmp_path: Path) -> None:
    """Only an explicit selection scope persists import results."""
    path = tmp_path / "imports.json"
    with ImportCache(path, b"rules"):
        cached_imports("import scoped\n", "", gate._imported)
    before = path.read_bytes()
    assert cached_imports("import outside\n", "", gate._imported) == frozenset(
        {"outside"}
    )
    assert path.read_bytes() == before


def test_unused_cache_scope_never_resolves_lazy_providers() -> None:
    """A selection without import extraction does not locate or read cache files."""

    def unused() -> Never:
        """Fail if an unused cache performs filesystem discovery."""
        raise AssertionError("unused cache provider was resolved")

    with ImportCache(unused, unused):
        pass


def test_documentation_selection_does_no_import_cache_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real documentation selector never resolves cache paths or script bytes."""

    def unused(*_args: object) -> None:
        """Fail if documentation selection reads or discovers the import cache."""
        raise AssertionError("documentation selection touched the import cache")

    monkeypatch.setattr(gate.surface_map, "cache_path", unused)
    monkeypatch.setattr(Path, "read_bytes", unused)
    assert gate.touched_surfaces(["README.md"]) == (
        ["cli/tests/test_temp_folder_guard.py"],
        False,
        [],
    )


def test_real_selector_reuses_imports_across_fresh_processes(tmp_path: Path) -> None:
    """A second fresh process reuses the stored imports and selects the same targets."""
    files = {
        "cli/src/ge_fixture/target.py": "from . import dependency\n",
        "cli/src/ge_fixture/dependency.py": "VALUE = 1\n",
        "cli/tests/test_target.py": (
            "from ge_fixture import target\n\ndef test_target():\n    assert target\n"
        ),
        "cli/tests/test_child.py": (
            "import subprocess, sys\n\ndef test_child():\n"
            "    subprocess.run([sys.executable, '-m', 'ge_fixture.target'])\n"
        ),
    }
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    results = []
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-c", SELECTOR_PROBE, str(Path(gate.__file__).parents[1])],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        results.append(json.loads(result.stdout))
    expected = ["cli/tests/test_child.py", "cli/tests/test_target.py"]
    assert results[0]["selection"] == results[1]["selection"] == [expected, False, []]
    # Four tracked files for the surface map, two for the import scan.
    assert results[0]["parses"] == 6
    assert results[1]["parses"] == 0
    assert (tmp_path / ".git/ge-import-cache.json").is_file()


def test_selector_scopes_persistence_and_fingerprints_its_extractor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selector reuses persisted imports and reparses when its script changes."""
    calls: list[int] = []
    parse = gate.ast.parse

    def counted(
        source: str, filename: str = "<unknown>", mode: str = "exec"
    ) -> ast.AST:
        """Count real parser work performed by the selected import extractor."""
        calls.append(1)
        return parse(source, filename, mode)

    def selected(_paths: list[str], **_: object) -> tuple[list[str], bool, list[str]]:
        """Exercise extraction within the public selector's real cache scope."""
        return sorted(gate._imports_for("from . import wired\n", "pkg")), False, []

    monkeypatch.setattr(
        gate.surface_map, "cache_path", lambda _: tmp_path / "ge-surface-map.json"
    )
    monkeypatch.setattr(gate, "_touched_surfaces", selected)
    monkeypatch.setattr(gate.ast, "parse", counted)
    gate._imported.cache_clear()
    assert gate.touched_surfaces(["source.py"])[0] == ["pkg", "pkg.wired"]
    assert len(calls) == 1
    assert (tmp_path / "ge-import-cache.json").is_file()
    gate._imported.cache_clear()
    assert gate.touched_surfaces(["source.py"])[0] == ["pkg", "pkg.wired"]
    assert len(calls) == 1
    changed = tmp_path / "changed-selector.py"
    changed.write_text("# Different extractor rules.\n")
    monkeypatch.setattr(gate, "__file__", str(changed))
    gate._imported.cache_clear()
    assert gate.touched_surfaces(["source.py"])[0] == ["pkg", "pkg.wired"]
    assert len(calls) == 2


def test_concurrent_writers_publish_private_complete_cache_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent publication can lose entries but never exposes partial cache data."""
    path = tmp_path / "imports.json"
    barrier = Barrier(2)
    published: list[dict[str, object]] = []
    replace = Path.replace

    def publish(source: Path, destination: Path) -> Path:
        """Inspect each private file before its atomic publication."""
        assert source.parent == path.parent
        assert stat.S_IMODE(source.stat().st_mode) == 0o600
        published.append(json.loads(source.read_text()))
        return replace(source, destination)

    def select(name: str) -> frozenset[str]:
        """Synchronize independent selection scopes after both have loaded the cache."""

        def parse(source: str, package: str) -> frozenset[str]:
            """Wait for the other writer before using the real import parser."""
            barrier.wait(timeout=10)
            return gate._imported(source, package)

        with ImportCache(path, b"rules-v1"):
            return cached_imports(f"from . import {name}\n", "pkg", parse)

    monkeypatch.setattr(Path, "replace", publish)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(select, ["alpha", "beta"]))
    assert results == [frozenset({"pkg", "pkg.alpha"}), frozenset({"pkg", "pkg.beta"})]
    assert len(published) == 2
    payload = json.loads(path.read_text())
    assert payload in published
    names = next(iter(payload["entries"].values()))
    retained = "alpha" if "pkg.alpha" in names else "beta"
    assert _probe(path, source=f"from . import {retained}\n")["parses"] == 0


def test_editing_the_delegated_parser_invalidates_the_import_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The cached links come from `surface_map.imported`, so its text is in the key."""
    fingerprints: list[Callable[[], bytes]] = []

    class Capture:
        """Stands in for the cache and keeps the fingerprint it was given."""

        def __init__(self, _path: object, fingerprint: Callable[[], bytes]) -> None:
            """Record *fingerprint*."""
            fingerprints.append(fingerprint)

        def __enter__(self) -> None:
            """Enter the scope."""

        def __exit__(self, *_details: object) -> None:
            """Leave the scope."""

    monkeypatch.setattr(gate, "ImportCache", Capture)
    monkeypatch.setattr(gate, "_touched_surfaces", lambda *_a, **_k: ([], False, []))
    gate.touched_surfaces([])
    before = fingerprints[0]()
    edited = tmp_path / "surface_map.py"
    edited.write_bytes(Path(gate.surface_map.__file__).read_bytes() + b"# edited\n")
    monkeypatch.setattr(gate.surface_map, "__file__", str(edited))
    assert fingerprints[0]() != before
