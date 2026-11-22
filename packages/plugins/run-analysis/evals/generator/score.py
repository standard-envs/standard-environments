"""Score recorded GE Analyze reports on the run-analysis rubric, in the eval's own grader image.

For each analysis: stage its inputs and fetch its report (snapshot.py, once per work folder), run
the collect hook's restore and check, then build the grader image from the same tests/ folder a
task ships and run its test.sh on the collected report (DOCKER_HOST=ssh://beast grades on the build
box). Prints one line per analysis and keeps each one's reward.json and reward-details.json under
its work folder. Run from
a checkout holding the root `.env`; the judge's credential comes from the environment, by the
names the code-review bundle's `judge_env` lists, or from `CODEX_AUTH_JSON_PATH` for Codex.
`--case <folder>` grades the case's own recorded report with its criteria rows and writes the
score as its baseline.json, which later runs of the case are read against.

    CODEX_AUTH_JSON_PATH=~/.codex/auth.json uv run python \
        packages/plugins/run-analysis/evals/generator/score.py --analysis 183ea869 \
        --judge codex --model gpt-6.1-sol --work ~/.cache/run-analysis-evals/scores
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

from ge_core.plugin_script import load
from ge_core.run_plugins import Plugin, copy_skill, plugin

HERE = Path(__file__).resolve().parent
collect_report = load(HERE / "collect_report.py")
generate = load(HERE / "generate.py")
snapshot = load(HERE / "snapshot.py")

#: The local grader image; Docker's layer cache keeps a rebuild to the rubric's own COPY.
IMAGE = "run-analysis-grader:local"
#: The grader's platform in production; its agy CLI ships for linux-x64 only.
PLATFORM = "linux/amd64"


def stage(analysis: str, case: Path) -> None:
    """Snapshot *analysis*'s inputs and report into *case*; a case already snapshotted only gets
    its staged files fetched by its pointer, so its committed files never change."""
    if (case / generate.CASE).is_file() and (case / generate.POINTER).is_file():
        if not (case / generate.REPORT).is_file():
            raise SystemExit(f"{case.name} holds no recorded report to grade")
        if not generate.inputs_current(case):
            asyncio.run(snapshot.fetch_inputs(case))
        return

    async def run() -> None:
        """Resolve the analysis's own target, then snapshot it with its report."""
        await snapshot.snapshot(await snapshot.analysis_target(analysis), None, analysis, case)

    asyncio.run(run())


def plugin_at(version: str | None, trees: Path) -> Plugin:
    """The run-analysis plugin at *version*, from this repository's history (the newest commit
    holding it), unpacked under *trees* once; the current plugin for its own version or None."""
    # Review note (gitar, PR 1125): a version names one tree only while every script change bumps it;
    # nothing under the plugin changed while it was 0.6.0 (#1054 to #1107), so Argon's checker is the
    # one the app ran. A case recorded on a version with several trees would need its commit in case.toml.
    found = plugin("run-analysis", generate.PACKAGE.parent)
    if version is None or version == found.version:
        return found
    rel = generate.PACKAGE.relative_to(generate.REPO_ROOT).as_posix()
    tree = trees / f"run-analysis@{version}"
    git = ["git", "-C", str(generate.REPO_ROOT)]
    if not tree.is_dir():
        commits = subprocess.run([*git, "log", "--format=%H", "--", f"{rel}/plugin.toml"],
                                 check=True, capture_output=True, text=True).stdout.split()  # fmt: skip
        commit = next((c for c in commits if tomllib.loads(subprocess.run(
            [*git, "show", f"{c}:{rel}/plugin.toml"], check=True, capture_output=True, text=True,
        ).stdout)["version"] == version), None)  # fmt: skip
        if commit is None:
            raise SystemExit(f"no commit holds run-analysis {version}")
        archive = subprocess.run([*git, "archive", "--format=tar", commit, rel], check=True,
                                 capture_output=True).stdout  # fmt: skip
        partial = tree.with_name(tree.name + ".partial")
        shutil.rmtree(partial, ignore_errors=True)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(partial, filter="data")
        partial.rename(tree)
    return plugin("run-analysis", tree / Path(rel).parent)


def collect(case: Path, run: Path, found: Plugin | None = None) -> Path:
    """Lay out the case's inputs and report as the agent left them and run the collect hook with
    *found*'s skill (the current one by default); returns the artifacts folder the grader reads."""
    facts = generate.case_facts(case)
    found = found or plugin("run-analysis", generate.PACKAGE.parent)
    skill = run / "skills" / found.skill.name
    copy_skill(found, skill)
    inputs = skill / found.inputs.folder
    out = run / "analysis"
    shutil.copytree(case / generate.LOCAL_INPUTS, inputs)
    out.mkdir(parents=True, exist_ok=True)
    with tarfile.open(case / generate.REPORT) as tar:
        tar.extractall(out, filter="data")
    order = run / "order.json"
    order.write_text(json.dumps(generate.order_facts(facts, case)))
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
          env: dict[str, str], case: Path | None = None) -> dict:  # fmt: skip
    """Grade one recorded report, as *case* when given (its own rows included); returns its
    reward.json."""
    work = root / analysis
    case = case or work / "case"
    stage(analysis, case)
    run = work / "run"
    shutil.rmtree(run, ignore_errors=True)
    # The app checked the report with the skill that wrote it, so the baseline does too.
    producer = plugin_at(generate.report_version(generate.case_facts(case)), root / "plugins")
    artifacts = collect(case, run, producer)
    criteria, multi_step = generate.load_scan(case)
    facts = {"previous": generate.case_facts(case).get("previous")}
    tests = run / "tests"
    generate.write_files(tests, generate.grader_files(
        case=facts, criteria=criteria, multi_step=multi_step, rows=generate.case_criteria(bundle, case, rows),
        bundle=bundle, shared=shared))  # fmt: skip
    verifier = work / "verifier"
    shutil.rmtree(verifier, ignore_errors=True)
    grade(tests, artifacts, verifier, env)
    return json.loads((verifier / "reward.json").read_text())


def write_baseline(case: Path, analysis: str, reward: dict, judge: str, model: str | None,
                   today: datetime.date | None = None) -> dict:  # fmt: skip
    """Record a case's recorded-report score as its baseline.json; returns what was written."""
    facts = generate.case_facts(case)
    if not str(facts.get("report", "")).startswith(analysis):
        raise SystemExit(f"{case.name} replays {facts.get('report')}, not {analysis}; its baseline is that report's")
    baseline = {"analysis": facts["report"], "judge": judge, "model": model,
                "graded": (today or datetime.date.today()).isoformat(), "reward": reward}  # fmt: skip
    (case / generate.BASELINE).write_text(json.dumps(baseline, indent=1, sort_keys=True) + "\n")
    return baseline


def main(argv: list[str] | None = None) -> int:
    """Score every --analysis and print one line each."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--analysis", action="append", required=True, help="a recorded analysis id or unique prefix")
    p.add_argument("--work", type=Path, required=True, help="one folder per analysis is kept under it")
    p.add_argument("--judge", required=True, help="Reward Kit agent backend: claude-code, codex, agy or fx")
    p.add_argument("--model", help="the judge's model")
    p.add_argument("--case", type=Path, help="with one --analysis, the case it is: write its baseline.json")
    args = p.parse_args(argv)
    if args.case and len(args.analysis) != 1:
        p.error("--case takes exactly one --analysis, the case's recorded report")
    bundle, shared = generate.load_bundle(HERE / "bundle.toml")
    rows = generate.load_criteria(bundle)
    env = judge_env(shared) | {"REWARDKIT_JUDGE": args.judge}
    if args.model:
        env["REWARDKIT_MODEL"] = args.model
    unscored = 0
    for analysis in args.analysis:
        try:
            reward = score(analysis, args.work.expanduser(), bundle, shared, rows, env, args.case)
        except (subprocess.CalledProcessError, FileNotFoundError, SystemExit, generate.GenerationError) as exc:
            print(analysis, f"not scored: {exc}", flush=True)
            unscored += 1
            continue
        print(analysis, " ".join(f"{k}={v:.2f}" for k, v in reward.items()), flush=True)
        if args.case:
            write_baseline(args.case, analysis, reward, args.judge, args.model)
            print(f"baseline written to {args.case / generate.BASELINE}", flush=True)
    return 1 if unscored else 0


if __name__ == "__main__":
    sys.exit(main())
