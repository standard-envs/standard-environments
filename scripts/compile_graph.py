"""The repository files a JavaScript package's own tsc compiles, which the pre-push gate
reads to select that package's checks for a change outside its folder."""

from __future__ import annotations

import functools
import subprocess
from pathlib import Path

# What tsc can compile or resolve; a change to anything else never reads a graph.
TSC_SUFFIXES = frozenset(
    {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json"}
)

# The files a package's node_modules is installed from.
PACKAGE_MANIFESTS = (
    "package.json",
    "pnpm-lock.yaml",
    "package-lock.json",
    "bun.lock",
    "bunfig.toml",
)

# Each declaration file's runtime module, which a package's tests load instead.
DECLARATION_RUNTIMES = {".d.ts": ".js", ".d.mts": ".mjs", ".d.cts": ".cjs"}


def _graph_entries(root: Path, path: Path) -> list[str]:
    """The repository files one compiled *path* stands for: itself, its runtime module,
    and the manifests of the nearest package under *root* that holds it."""
    name = path.as_posix()
    runtimes = [
        name.removesuffix(declaration) + runtime
        for declaration, runtime in DECLARATION_RUNTIMES.items()
        if name.endswith(declaration)
    ]
    package = next(
        (
            folder
            for folder in path.parents
            if (root / folder / "package.json").is_file()
        ),
        None,
    )
    manifests = [
        (package / manifest).as_posix()
        for manifest in PACKAGE_MANIFESTS
        if package is not None and (root / package / manifest).is_file()
    ]
    return [name, *runtimes, *manifests]


def _unavailable(tsconfig: str, reason: str) -> None:
    """Print the one hook line saying why *tsconfig*'s graph is missing, so the
    fail-closed selection that follows is never silent."""
    print(
        f"pre-push: no compile graph for {tsconfig}, so its package's checks run: "
        f"{reason}",
        flush=True,
    )


def _finished(command: list[str], root: str, tsconfig: str) -> str | None:
    """*command*'s output when it runs in *root* and exits 0; otherwise None, after
    the hook line naming its exit code and last error line, or why it did not start."""
    # Review (pre-push), shown invalid: no timeout, as Code rule 12 allows no cap
    # without a recorded incident, and no tsc hang is on record.
    try:
        ran = subprocess.run(
            command, cwd=root, capture_output=True, text=True, check=False
        )
    except OSError as error:
        _unavailable(tsconfig, f"{command[0]} could not start ({error})")
        return None
    if ran.returncode:
        last = (ran.stderr.strip() or ran.stdout.strip() or "no output").splitlines()
        _unavailable(
            tsconfig, f"`{' '.join(command)}` exited {ran.returncode}: {last[-1]}"
        )
        return None
    return ran.stdout


@functools.cache
def compile_graph(
    root: str, tsconfig: str, install: tuple[str, ...]
) -> frozenset[str] | None:
    """The repository files under *root* that *tsconfig*'s package tsc compiles or
    installs from, running *install* when that tsc is absent; None if either fails."""
    tsc = Path(root, tsconfig).parent / "node_modules" / ".bin" / "tsc"
    if not tsc.is_file():
        if _finished(list(install), str(Path(root, tsconfig).parent), tsconfig) is None:
            return None
        if not tsc.is_file():
            _unavailable(tsconfig, f"`{' '.join(install)}` left no {tsc}")
            return None
    listed = _finished([str(tsc), "-p", tsconfig, "--listFilesOnly"], root, tsconfig)
    if listed is None:
        return None
    base = Path(root)
    files = (Path(line).resolve() for line in listed.splitlines() if line)
    return frozenset(
        entry
        for path in files
        if path.is_relative_to(base)
        and "node_modules" not in path.relative_to(base).parts
        for entry in _graph_entries(base, path.relative_to(base))
    )


def reads_graph(path: str) -> bool:
    """Whether a change to *path* can alter a compile graph: TS, JS, JSON or a
    package manifest."""
    return Path(path).suffix in TSC_SUFFIXES or Path(path).name in PACKAGE_MANIFESTS


def reached(path: str, graph: frozenset[str]) -> bool:
    """Whether *graph* holds a file in *path*'s folder, to two levels, where a deleted
    file may have been compiled; tsc skips a missing import and still exits 0."""
    folder = Path(path).parent.parts[:2]
    return any(Path(name).parent.parts[:2] == folder for name in graph)
