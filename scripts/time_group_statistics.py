"""Time `group_statistics` and its parts on seeded fixtures, or dump its output as JSON
to compare two revisions byte for byte."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import statistics
import sys
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
#: The module timed unless `--module` names another revision's copy of it.
MODULE = (
    ROOT / "services" / "api" / "src" / "ge_api" / "services" / "analyze_statistics.py"
)
#: The fixture PR 01's benchmark times: 10 groups by 330 tasks, one attempt.
DEFAULT_FIXTURE = "10x330"
REPETITIONS = 5
#: The parts timed on their own, as `group_statistics` calls them.
PARTS = (
    "_duplicate_marks",
    "_field",
    "_task_quality",
    "rasch",
    "clean",
    "pair",
    "_config_record",
)


def load_module(path: Path) -> ModuleType:
    """Import the file at *path* as a module of its own, so another revision's copy
    loads beside the working tree's."""
    spec = importlib.util.spec_from_file_location("analyze_statistics_timed", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def fixtures() -> dict[str, Callable[[], Any]]:
    """The seeded fixtures the API tests record their golden values on."""
    tests = str(ROOT / "services" / "api" / "tests")
    if tests not in sys.path:
        sys.path.insert(0, tests)
    from analyze_statistics_support import FIXTURES

    return dict(FIXTURES)


def dump(module: ModuleType, names: Sequence[str], folder: Path) -> list[str]:
    """Write each fixture's output to `<name>.json`, floats as repr, and return a
    `name sha256 characters` line per file."""
    made, lines = fixtures(), []
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        text = json.dumps(module.group_statistics(*made[name]()), allow_nan=False)
        (folder / f"{name}.json").write_text(text + "\n")
        digest = hashlib.sha256(text.encode()).hexdigest()
        lines.append(f"{name} {digest} {len(text)}")
    return lines


def timed(fn: Callable[[], Any], repetitions: int) -> tuple[float, float]:
    """Best and median seconds over *repetitions* calls of *fn*."""
    runs = []
    for _ in range(repetitions):
        start = time.perf_counter()
        fn()
        runs.append(time.perf_counter() - start)
    return min(runs), statistics.median(runs)


def recorded(module: ModuleType, run: Callable[[], Any]) -> dict[str, list[tuple]]:
    """Every call of each part during one *run*, as (args, kwargs); a part the module
    lacks (an older revision) records none."""
    seen: dict[str, list[tuple]] = {name: [] for name in PARTS}
    original = {name: getattr(module, name) for name in PARTS if hasattr(module, name)}

    def wrap(name: str) -> Callable[..., Any]:
        """The part, noting each call's arguments before it runs."""

        def call(*args: Any, **kwargs: Any) -> Any:
            """Note this call's arguments (`clean`'s first only), then run the part."""
            if name != "clean" or not seen[name]:
                seen[name].append((args, kwargs))
            return original[name](*args, **kwargs)

        return call

    for name in original:
        setattr(module, name, wrap(name))
    try:
        run()
    finally:
        for name, fn in original.items():
            setattr(module, name, fn)
    return seen


def replay(fn: Callable[..., Any], calls: list[tuple]) -> list[Any]:
    """Every recorded call of one part, in order."""
    return [fn(*args, **kwargs) for args, kwargs in calls]


def table(
    module: ModuleType, names: Sequence[str], repetitions: int, parts: bool
) -> list[str]:
    """One line per fixture for the whole call; with *parts*, one per part below it."""
    made, lines = fixtures(), []
    for name in names:
        fixture = made[name]()

        def whole_call(fixture: Any = fixture) -> Any:
            """One `group_statistics` call on this fixture."""
            return module.group_statistics(*fixture)

        whole = timed(whole_call, repetitions)
        lines.append(
            f"{name:12s} group_statistics  best {whole[0]:.3f}  median {whole[1]:.3f}"
        )
        if not parts:
            continue
        calls = recorded(module, whole_call)
        for part, made_calls in calls.items():
            if not made_calls:
                continue

            again = partial(replay, getattr(module, part), made_calls)
            best, median = timed(again, repetitions)
            lines.append(f"{'':12s} {part:17s} best {best:.3f}  median {median:.3f}")
    return lines


def main(argv: Sequence[str] | None = None) -> None:
    """Print the timings, or with `--dump` write each fixture's output as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", action="append", help=f"default {DEFAULT_FIXTURE}")
    parser.add_argument("--all", action="store_true", help="every fixture")
    parser.add_argument("--repetitions", type=int, default=REPETITIONS)
    parser.add_argument("--parts", action="store_true", help="time each part too")
    parser.add_argument("--dump", type=Path, help="write each output here, no timing")
    parser.add_argument("--module", type=Path, default=MODULE, help="another copy")
    args = parser.parse_args(argv)
    module = load_module(args.module)
    known = fixtures()
    names = sorted(known) if args.all else args.fixture or [DEFAULT_FIXTURE]
    if unknown := sorted(set(names) - set(known)):
        parser.error(f"unknown fixture {unknown}; choose from {sorted(known)}")
    if args.dump:
        print("\n".join(dump(module, names, args.dump)))
        return
    print(f"machine: {platform.platform()} {platform.machine()}")
    print(f"python: {platform.python_version()} numpy: {np.__version__}")
    print(f"module: {args.module}  load: {os.getloadavg()[0]:.1f}")
    print("\n".join(table(module, names, args.repetitions, args.parts)))


if __name__ == "__main__":
    main()
