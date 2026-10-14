"""Score recorded GE Analyze reports on the run-analysis rubric, in the eval's own grader image.

For each analysis: stage its inputs and fetch its report (snapshot.py, once per work folder), run
the collect hook's restore and check, then build the grader image from the same tests/ folder a
task ships and run its test.sh on the collected report (DOCKER_HOST=ssh://beast grades on the build
box). Prints one line per analysis and keeps each one's reward.json and reward-details.json under
its work folder. Run from
a checkout holding the root `.env`; the judge's credential comes from the environment, by the
names the code-review bundle's `judge_env` lists, or from `CODEX_AUTH_JSON_PATH` for Codex.

    CODEX_AUTH_JSON_PATH=~/.codex/auth.json uv run python \
        packages/plugins/run-analysis/evals/generator/score.py --analysis 183ea869 \
        --judge codex --model gpt-6.1-sol --work ~/.cache/run-analysis-evals/scores
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent

import collect_report  # noqa: E402
import generate  # noqa: E402
import snapshot  # noqa: E402

from ge_core.run_plugins import copy_skill, plugin  # noqa: E402

#: The local grader image; Docker's layer cache keeps a rebuild to the rubric's own COPY.
IMAGE = "run-analysis-grader:local"
#: The grader's platform in production; its agy CLI ships for linux-x64 only.
PLATFORM = "linux/amd64"


def stage(analysis: str, case: Path) -> None:
    """Snapshot *analysis*'s inputs and report into *case*, unless an earlier run already did."""
    if (case / generate.INPUTS).is_file() and (case / generate.REPORT).is_file():
        return

    async def run() -> None:
        """Resolve the analysis's own target, then snapshot it with its report."""
        await snapshot.snapshot(await snapshot.analysis_target(analysis), None, analysis, case)

    asyncio.run(run())


def collect(case: Path, run: Path) -> Path:
    """Lay out the case's inputs and recorded report as the agent left them, then run the collect
    hook; returns the artifacts folder the grader reads."""
    facts = tomllib.loads((case / "case.toml").read_text())
    found = plugin("run-analysis", generate.PACKAGE.parent)
    skill = run / "skills" / found.skill.name
    copy_skill(found, skill)
    inputs = skill / found.inputs.folder
    out = run / "analysis"
    for archive, into in ((case / generate.INPUTS, inputs), (case / generate.REPORT, out)):
        into.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as tar:
            tar.extractall(into, filter="data")
    order = run / "order.json"
    order.write_text(json.dumps({"target": facts["target"], "target_ids": facts["target_ids"]}))
    artifacts = run / "artifacts"
    collect_report.collect(found.folder / "plugin.toml", skill, inputs, order, out, artifacts)
    return artifacts


def judge_env(shared: dict) -> dict[str, str]:
    """The judge settings and credentials to hand the grader, read from this environment."""
    env = {name: os.environ[name] for name in shared["grader"]["judge_env"] if os.environ.get(name)}
    path = os.environ.get("CODEX_AUTH_JSON_PATH")
    if path and "CODEX_AUTH_JSON" not in env:
        env["CODEX_AUTH_JSON"] = Path(path).expanduser().read_text()  # Reward Kit's Codex backend reads this name
    return env


def grade(tests: Path, artifacts: Path, verifier: Path, env: dict[str, str]) -> None:
    """Build the grader from *tests* and run its test.sh on *artifacts*, as Harbor's verifier does."""
    subprocess.run(
        ["docker", "build", "-q", "--platform", PLATFORM, "-t", IMAGE, str(tests)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    # Files are copied in and out rather than mounted, so DOCKER_HOST=ssh://beast grades there too.
    command = ["docker", "create", "--platform", PLATFORM]
    for name in env:
        command += ["-e", name]  # the value travels in the process environment, never the command line
    created = subprocess.run([*command, IMAGE, "bash", "/tests/test.sh"], check=True, env=os.environ | env,
                             capture_output=True, text=True)  # fmt: skip
    container = created.stdout.strip()
    try:
        bundle = artifacts.parent / "artifacts.tar"
        with tarfile.open(bundle, "w") as tar:
            tar.add(artifacts, arcname="logs/artifacts")
        subprocess.run(["docker", "cp", "-", f"{container}:/"], check=True, stdin=bundle.open("rb"))
        started = subprocess.run(["docker", "start", "-a", container], check=False)
        verifier.mkdir(parents=True, exist_ok=True)
        subprocess.run(["docker", "cp", f"{container}:/logs/verifier/.", str(verifier)], check=False)
        if started.returncode != 0:
            raise subprocess.CalledProcessError(started.returncode, "test.sh")
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=False, capture_output=True)


def score(analysis: str, root: Path, bundle: dict, shared: dict, rows: dict[str, dict],
          env: dict[str, str]) -> dict:  # fmt: skip
    """Grade one recorded report; returns its reward.json."""
    work = root / analysis
    case = work / "case"
    stage(analysis, case)
    run = work / "run"
    shutil.rmtree(run, ignore_errors=True)
    artifacts = collect(case, run)
    criteria, multi_step = generate.scan_inputs(case / generate.INPUTS)
    facts = {"previous": tomllib.loads((case / "case.toml").read_text()).get("previous")}
    tests = run / "tests"
    generate.write_files(tests, generate.grader_files(
        case=facts, criteria=criteria, multi_step=multi_step, rows=rows, bundle=bundle, shared=shared))  # fmt: skip
    verifier = work / "verifier"
    shutil.rmtree(verifier, ignore_errors=True)
    grade(tests, artifacts, verifier, env)
    return json.loads((verifier / "reward.json").read_text())


def main(argv: list[str] | None = None) -> int:
    """Score every --analysis and print one line each."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--analysis", action="append", required=True, help="a recorded analysis id or unique prefix")
    p.add_argument("--work", type=Path, required=True, help="one folder per analysis is kept under it")
    p.add_argument("--judge", required=True, help="Reward Kit agent backend: claude-code, codex, agy or fx")
    p.add_argument("--model", help="the judge's model")
    args = p.parse_args(argv)
    bundle, shared = generate.load_bundle(HERE / "bundle.toml")
    rows = generate.load_criteria(bundle)
    env = judge_env(shared) | {"REWARDKIT_JUDGE": args.judge}
    if args.model:
        env["REWARDKIT_MODEL"] = args.model
    for analysis in args.analysis:
        try:
            reward = score(analysis, args.work.expanduser(), bundle, shared, rows, env)
        except (subprocess.CalledProcessError, FileNotFoundError, SystemExit) as exc:
            print(analysis, f"not scored: {exc}", flush=True)
            continue
        print(analysis, " ".join(f"{k}={v:.2f}" for k, v in reward.items()), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
