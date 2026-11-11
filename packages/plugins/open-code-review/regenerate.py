"""Write this repository's Open Code Review eval tasks with the fork's generator.

    python3 packages/plugins/open-code-review/regenerate.py [--check | --digest]

The generator lives in the Open Code Review fork (`evals/generator/generate.py`). This fetches
the fork at the commit `source.toml` names, runs that generator on `cases.toml`, and records the
commit beside the tasks. `--check` fails when the committed tasks differ from a fresh run;
`--digest` prints a digest of the generator commit, the cases and what the generator reads from
each case's team task. Needs git and Go on PATH.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "source.toml"
CASES = HERE / "cases.toml"
TASKS = HERE / "evals" / "tasks"
GENERATED_FROM = HERE / "evals" / "generated-from.toml"
CACHE = Path(os.environ.get("OCR_EVALS_CACHE", Path.home() / ".cache" / "ocr-evals"))
# As in the fork's generate.py: a team task's twin, and the line that carries a case's intent.
JUDGE_SUFFIX = "-llm-judge"
INTENT_PREFIX = "What the change is meant to do: "


def _git(repo: Path, *argv: str) -> str:
    """Run git in repo and return its output, stripped."""
    done = subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def fork_checkout(source: dict) -> Path:
    """The fork at the pinned commit, cloned once into the cache with its history."""
    commit = source["commit"]
    checkout = CACHE / "fork" / commit[:12]
    if not (checkout / ".git").exists():
        checkout.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "-q", "--filter=blob:none", "--no-checkout", source["repo"], str(checkout)],
            check=True,
        )  # fmt: skip
        _git(checkout, "checkout", "-q", commit)
    if _git(checkout, "rev-parse", "HEAD") != commit:
        raise SystemExit(f"{checkout} is not at {commit}; remove it and run again")
    return checkout


def _team_inputs(folder: Path) -> list[tuple[str, bytes]]:
    """What the generator reads from one team task: snapshot, image, known issues, grader, intent."""
    last = tomllib.loads((folder / "task.toml").read_text())["steps"][-1]["name"]
    files = [folder / "task.toml", folder / "environment" / "Dockerfile", folder / "environment" / "repo.tar.gz"]
    files += sorted(folder.glob("steps/*/solution/findings.*.json"))
    files += sorted(p for p in (folder / "steps" / last / "tests").rglob("*") if p.is_file())
    found = [(p.relative_to(folder).as_posix(), p.read_bytes()) for p in files]
    for path in sorted(folder.glob("steps/*/instruction.md")):
        lines = [line for line in path.read_text().splitlines() if line.startswith(INTENT_PREFIX)]
        found.append((path.relative_to(folder).as_posix(), "\n".join(lines).encode()))
    return found


def tree_digest(folder: Path) -> str:
    """A digest of every file under a folder: its path, whether it is executable, and its bytes."""
    found = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        mode = b"x" if path.stat().st_mode & 0o111 else b"-"
        found.update(path.relative_to(folder).as_posix().encode() + b"\0" + mode + b"\0")
        found.update(hashlib.sha256(path.read_bytes()).digest())
    return found.hexdigest()


def digest() -> str:
    """A digest that moves when the generator commit, the cases or a case's team task inputs move."""
    found = hashlib.sha256()
    for path in (SOURCE, CASES):
        found.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    cases = tomllib.loads(CASES.read_text())
    for row in cases["cases"]:
        base = CASES.parent / cases["sources"][row["source"]]["path"] / row["task"]
        for folder in (base, base.with_name(base.name + JUDGE_SUFFIX)):
            for name, content in _team_inputs(folder) if folder.is_dir() else []:
                found.update(f"{folder.name}/{name}".encode() + b"\0" + content + b"\0")
    return found.hexdigest()


def main(argv: list[str] | None = None) -> int:
    """Regenerate the tasks, check them against a fresh run, or print the digest."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--check", action="store_true", help="fail when the tasks differ from a fresh run")
    p.add_argument("--digest", action="store_true", help="print the pipeline digest and exit")
    args = p.parse_args(argv)
    if args.digest:
        print(digest())
        return 0
    source = tomllib.loads(SOURCE.read_text())
    generator = fork_checkout(source) / "evals" / "generator" / "generate.py"
    command = [sys.executable, str(generator), "--cases", str(CASES), "--out", str(TASKS)]
    code = subprocess.run(command + (["--check"] if args.check else [])).returncode
    if code == 0 and not args.check:
        GENERATED_FROM.write_text(f'commit = "{source["commit"]}"\ntree = "{tree_digest(TASKS)}"\n')
    return code


if __name__ == "__main__":
    sys.exit(main())
