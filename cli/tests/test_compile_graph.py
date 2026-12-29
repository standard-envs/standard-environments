"""Motion's compile graph itself: what its tsc lists, and how a failed or missing
install or tsc fails closed to running Motion's check."""

import json
import re
from pathlib import Path

import pytest

from scripts import run_touched_tests as gate
from scripts.repo_scans import scanned_files

REAL_COMPILE_GRAPH = gate.compile_graph
ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = {"motion": ("motion/src/**/*.ts*",), "web": ("web/src/**/*.ts*",)}


def test_motions_graph_holds_every_web_file_its_sources_import() -> None:
    """Each web file motion imports through `@/` is in the graph its tsc lists."""
    imported = {
        name
        for source in scanned_files(ROOT, SCANS["motion"], untracked=True)
        for name in re.findall(r'from "@/([^"]+)"', source.read_text())
    }
    files = {
        str(path.relative_to(ROOT))
        for path in scanned_files(ROOT, SCANS["web"], untracked=True)
        if path.relative_to(ROOT / "web/src").as_posix().partition(".ts")[0] in imported
    }
    graph = REAL_COMPILE_GRAPH(str(ROOT), *gate.NODE_PACKAGE_GRAPHS["motion/"])
    assert files and graph is not None and files <= graph
    # #2518: a web file Motion compiles only through another web file's import still
    # selects its check, so a graph that stops listing it must fail here.
    assert "web/src/data/client.ts" in graph


def test_no_package_motion_compiles_links_a_local_folder() -> None:
    """Motion's graph lists the same repo files cold or installed only while no package
    it compiles links a local folder, which tsc would reach through node_modules."""
    graph = REAL_COMPILE_GRAPH(str(ROOT), *gate.NODE_PACKAGE_GRAPHS["motion/"])
    assert graph is not None
    manifests = [name for name in graph if name.endswith("package.json")]
    linked = [
        (manifest, name)
        for manifest in manifests
        for field in ("dependencies", "devDependencies", "optionalDependencies")
        for name, spec in json.loads((ROOT / manifest).read_text())
        .get(field, {})
        .items()
        if spec.startswith((".", "/", "link:", "file:", "workspace:", "portal:"))
    ]
    assert manifests and linked == []


def _stub_tsc(root: Path, listed: list[str]) -> Path:
    """Write a stub tsc beside *root* that prints *listed*, one absolute path a line,
    as `tsc --listFilesOnly` does; the caller puts it in place."""
    stub = root.parent / f"{root.name}-tsc"
    stub.write_text("#!/bin/sh\ncat <<'EOF'\n" + "\n".join(listed) + "\nEOF\n")
    stub.chmod(0o755)
    return stub


def _use_graph(root: Path, monkeypatch: pytest.MonkeyPatch, install: list[str]) -> None:
    """Select from the real graph code at *root*, with *install* as motion's install."""
    monkeypatch.setattr(gate, "compile_graph", REAL_COMPILE_GRAPH)
    monkeypatch.setitem(
        gate.NODE_PACKAGE_GRAPHS, "motion/", ("motion/tsconfig.json", tuple(install))
    )
    monkeypatch.chdir(root)
    REAL_COMPILE_GRAPH.cache_clear()


def test_a_failed_install_or_tsc_runs_motion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When motion's install fails, installs no tsc, or its tsc fails, a changed TS
    path outside motion runs Motion's check."""
    root = tmp_path.resolve()
    (root / "motion").mkdir()
    for install in (["false"], ["true"]):
        _use_graph(root, monkeypatch, install)
        assert gate.node_packages(["web/src/page.tsx"]) == ["motion/"]

    tsc = root / "motion/node_modules/.bin/tsc"
    tsc.parent.mkdir(parents=True)
    tsc.write_text("#!/bin/sh\nexit 2\n")
    tsc.chmod(0o755)
    _use_graph(root, monkeypatch, ["false"])
    assert gate.node_packages(["web/src/page.tsx"]) == ["motion/"]


def test_an_install_or_tsc_that_cannot_start_runs_motion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An install command that is not there, or a tsc that cannot be executed, fails
    closed like a failed run instead of stopping the gate (#2530 review)."""
    root = tmp_path.resolve()
    (root / "motion").mkdir()
    _use_graph(root, monkeypatch, [str(root / "no-such-pnpm")])
    assert gate.node_packages(["web/src/page.tsx"]) == ["motion/"]

    tsc = root / "motion/node_modules/.bin/tsc"
    tsc.parent.mkdir(parents=True)
    tsc.write_text("#!/bin/sh\necho\n")
    _use_graph(root, monkeypatch, ["false"])
    assert gate.node_packages(["web/src/page.tsx"]) == ["motion/"]


def test_a_fail_closed_graph_prints_one_line_saying_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each fail-closed fallback prints one hook line with the command's exit code and
    last error line, why it could not start, or that no tsc was left (#2530 review)."""
    root = tmp_path.resolve()
    (root / "motion").mkdir()
    failing = ["sh", "-c", "echo progress; echo ERR_PNPM_LOCK stale >&2; exit 3"]
    tsc = root / "motion/node_modules/.bin/tsc"
    cases = [
        (failing, "exited 3: ERR_PNPM_LOCK stale"),
        (["true"], f"`true` left no {tsc}"),
        ([str(root / "no-such-pnpm")], "no-such-pnpm could not start"),
    ]
    for install, why in cases:
        _use_graph(root, monkeypatch, install)
        assert gate.node_packages(["web/src/page.tsx"]) == ["motion/"]
        lines = [
            x for x in capsys.readouterr().out.splitlines() if "compile graph" in x
        ]
        assert len(lines) == 1 and why in lines[0], (why, lines)

    tsc.parent.mkdir(parents=True)
    tsc.write_text("#!/bin/sh\necho 'error TS5058: no tsconfig' >&2\nexit 2\n")
    tsc.chmod(0o755)
    _use_graph(root, monkeypatch, ["false"])
    assert gate.node_packages(["web/src/page.tsx"]) == ["motion/"]
    lines = [x for x in capsys.readouterr().out.splitlines() if "compile graph" in x]
    assert len(lines) == 1 and "exited 2: error TS5058: no tsconfig" in lines[0]


def test_a_missing_tsc_is_installed_and_its_graph_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no tsc in place the gate runs motion's install first and selects from the
    graph that tsc lists, as a fresh scratch tree must."""
    root = (tmp_path / "repo").resolve()
    (root / "web/src").mkdir(parents=True)
    (root / "motion").mkdir()
    (root / "motion/bun.lock").touch()
    (root / "web/src/page.tsx").write_text("export {};\n")
    stub = _stub_tsc(root, [str(root / "web/src/used.ts")])
    bin_dir = "node_modules/.bin"
    install = [
        "sh",
        "-c",
        'mkdir -p "$2" && cp "$1" "$2/tsc"',
        "sh",
        str(stub),
        bin_dir,
    ]
    _use_graph(root, monkeypatch, install)
    assert gate.node_packages(["web/src/page.tsx"]) == []
    assert gate.node_packages(["web/src/used.ts"]) == ["motion/"]


def test_the_graph_holds_compiled_files_runtime_modules_and_package_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The graph keeps compiled repository files, each declaration's runtime module and
    its package's manifests, and drops node_modules and outside files at any root."""
    root = (tmp_path / "node_modules/repo").resolve()
    for name in ("web/package.json", "web/pnpm-lock.yaml", "motion/package.json"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("{}\n")
    listed = [
        str(root / "web/src/used.ts"),
        str(root / "web/src/lib/patterns.d.mts"),
        str(root / "motion/src/board.ts"),
        str(root / "motion/node_modules/typescript/lib/lib.d.ts"),
        "/elsewhere/outside.d.ts",
    ]
    tsc = root / "motion/node_modules/.bin/tsc"
    tsc.parent.mkdir(parents=True)
    tsc.symlink_to(_stub_tsc(root, listed))
    _use_graph(root, monkeypatch, ["false"])
    assert REAL_COMPILE_GRAPH(str(root), *gate.NODE_PACKAGE_GRAPHS["motion/"]) == {
        "web/src/used.ts",
        "web/src/lib/patterns.d.mts",
        "web/src/lib/patterns.mjs",
        "web/package.json",
        "web/pnpm-lock.yaml",
        "motion/src/board.ts",
        "motion/package.json",
    }
    for changed in ("web/pnpm-lock.yaml", "web/src/lib/patterns.mjs"):
        assert gate.node_packages([changed]) == ["motion/"]


@pytest.mark.parametrize("manifest", ["bun.lock", "bunfig.toml"])
def test_a_bun_roots_lock_and_config_are_graph_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: str
) -> None:
    """A Bun root's lock and config decide its installed tree, so the graph holds
    them and a change to either, or its deletion, selects the package."""
    root = (tmp_path / "repo").resolve()
    for name in ("web/package.json", f"web/{manifest}", "motion/package.json"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("{}\n")
    tsc = root / "motion/node_modules/.bin/tsc"
    tsc.parent.mkdir(parents=True)
    tsc.symlink_to(_stub_tsc(root, [str(root / "web/src/used.ts")]))
    _use_graph(root, monkeypatch, ["false"])
    graph = REAL_COMPILE_GRAPH(str(root), *gate.NODE_PACKAGE_GRAPHS["motion/"])
    assert graph is not None and f"web/{manifest}" in graph
    assert gate.node_packages([f"web/{manifest}"]) == ["motion/"]
    (root / "web" / manifest).unlink()
    assert gate.node_packages([f"web/{manifest}"]) == ["motion/"]
