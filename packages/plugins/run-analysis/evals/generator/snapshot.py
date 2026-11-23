"""A case's frozen inputs: what GE Analyze stages for one run group, named in the content store.

Runs the app's own staging (`ge_api.plugin_inputs.stage_plugin_run`) for a target, as the
principal the app would read it as, so the case holds exactly what the plugin reads in production.
The target is a recorded analysis's (its launcher reads it, and its report becomes the case's
solution), a run group's (its submitter reads it; `--report` names a recorded analysis of that
group to replay) or a set of named jobs' (`--jobs`, read as their one submitter); `--previous`
stages an earlier analysis's recommendations, which the app allows only for a different run group.
Run once per case from a checkout holding the root `.env`. It writes the pointer to the staged
files (`inputs.cas.toml`), what they hold (`scan.json`), the skill's plan for them (`plan.json`:
which agents run, so the task's steps) and `case.toml`, all committed, plus the files themselves
in `inputs/` for local runs (gitignored). `--criteria` adds the principal's notes on the recorded
report as the case's own rubric rows (`criteria.toml`); `--replan <case>` records the plan of a
case snapshotted before plans were recorded. `--trim <case> --keep <n>` cuts a round case to n of
its members, each capability in turn, and stores them as the case's new inputs.

    uv run python packages/plugins/run-analysis/evals/generator/snapshot.py \
        --analysis 183ea869 --out packages/plugins/run-analysis/evals/generator/cases/<slug>
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import IO

import sqlalchemy as sa

from ge_api.analysis_targets import AnalysisTarget
from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.db.tables import Analysis, JobSubmission, RunGroup, User
from ge_api.plugin_inputs import RESPONSES_FILE, StagingTarget, run_reads, stage_plugin_run, staging_target
from ge_api.services.analyses import AnalysisTargetSpec
from ge_api.settings import get_api_settings
from ge_core.adapters.factory import build_services
from ge_core.bundle import skill_reference_parts
from ge_core.layer_manifest import LayerEntry, decode_layer_manifest, encode_layer_manifest, read_layer_manifest
from ge_core.plugin_exec import stage_run_files, staged_input_digest
from ge_core.plugin_script import load
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import RUN_FILES_LIST, Plugin, copy_skill, plugin, plugins_root

generate = load(Path(__file__).resolve().parent / "generate.py")

#: Every archive member gets this time and mode, so a snapshot is byte-stable.
FIXED_MTIME = 946684800
#: Where the skill runs its fetch and plan on a case's inputs; throwaway, outside the repository.
PLAN_WORK = Path.home() / ".cache" / "run-analysis-evals" / "plans"
#: The plan's agent counts and groups a case records; the rest of ra_plan's output is per run.
PLAN_FIELDS = ("groups", "helpers", "helper_agents", "master_agents", "total_agents")


async def _one(model, column, prefix: str):
    """The one row of *model* whose id *column* starts with *prefix*."""
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(sa.select(model).where(sa.cast(column, sa.String).like(f"{prefix}%")))).all()
    if len(rows) != 1:
        raise SystemExit(f"{len(rows)} {model.__name__} rows start with {prefix!r}; give more of the id")
    return rows[0]


async def _submitter(user_id: str) -> Principal:
    """The submitter *user_id* as the app reads their own run, a contributor when no role is stored."""
    async with get_sessionmaker()() as session:
        role = await session.scalar(sa.select(User.role).where(User.user_id == user_id))
    return Principal(user_id=user_id, role=role or Role.CONTRIBUTOR)


async def group_target(prefix: str) -> StagingTarget:
    """A run group's target, read as its submitter, as the app reads a launcher's own run."""
    group = await _one(RunGroup, RunGroup.group_id, prefix)
    spec = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id)
    return StagingTarget(spec, await _submitter(group.submitted_by))


async def jobs_target(prefixes: list[str]) -> StagingTarget:
    """Named jobs' target, read as their one submitter, so a case stages exactly the attempts it names."""
    jobs = [await _one(JobSubmission, JobSubmission.job_id, prefix) for prefix in prefixes]
    submitters = {job.submitted_by for job in jobs}
    if len(submitters) != 1 or None in submitters:
        raise SystemExit(f"the jobs have submitters {sorted(map(str, submitters))}; a case is read as one")
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=tuple(job.job_id for job in jobs))
    return StagingTarget(spec, await _submitter(submitters.pop()))


async def analysis_target(prefix: str) -> StagingTarget:
    """A recorded analysis's own target and launcher."""
    analysis = await _one(Analysis, Analysis.analysis_id, prefix)
    async with get_sessionmaker()() as session:
        return await staging_target(session, analysis)


def target_ids(target: StagingTarget, report: Analysis | None) -> list[str]:
    """The ids the analyst is given for *target*, as the app's instruction names them."""
    spec = target.spec
    if spec.kind is AnalysisTarget.JOBS:
        return [str(job_id) for job_id in spec.job_ids]
    if spec.kind is AnalysisTarget.COMPARISON:
        # The worker names a comparison by the comparison analysis itself (`_target_ids`).
        if report is None:
            raise SystemExit("a comparison case is snapshotted from its analysis: --analysis")
        return [str(report.analysis_id)]
    return [str(spec.group_id if spec.kind is AnalysisTarget.RUN_GROUP else spec.round_id)]


def case_toml(target: StagingTarget, report: Analysis | None, split: str | None = None) -> str:
    """The case's machine facts: the target the analyst is given and what was staged with it."""
    previous = target.previous_analysis_id
    # Values go through json.dumps, a valid TOML basic string, since a published report's
    # producer, agent and model come from its upload.
    q = json.dumps
    lines = [
        "# Written by snapshot.py beside inputs.cas.toml and scan.json; regenerate them together.",
        f"target = {q(target.spec.kind.value)}",
        "target_ids = [" + ", ".join(q(i) for i in target_ids(target, report)) + "]",
        f"previous = {q(str(previous))}" if previous else "# previous: none staged",
    ]
    if report is not None:
        lines += [f"report = {q(str(report.analysis_id))}  # " + " ".join(f"{report.agent} {report.model}".split()),
                  "# The skill version that wrote the report: its check is the one the report passed.",
                  f"report_producer = {q(report.producer)}"]  # fmt: skip
    if split:
        lines.append(f"split = {q(split)}  # a label: do not tune the skill against this case")
    return "\n".join(lines) + "\n"


def _script(skill: Path, name: str, *args: str) -> dict:
    """Run one of the skill's scripts as the app's analyst does and return its JSON output."""
    done = subprocess.run([sys.executable, "-E", "-s", str(skill / "scripts" / name), *args, "--json"],
                          capture_output=True, text=True, check=False)  # fmt: skip
    if done.returncode != 0:
        raise SystemExit(f"{name} failed ({done.returncode}): {done.stderr.strip()[-2000:]}")
    return json.loads(done.stdout)


def plan_facts(found: Plugin, case: dict, inputs: Path) -> dict:
    """The skill's own plan for a case's staged *inputs*: the app's fetch, then the skill's step 2,
    run in a throwaway folder."""
    PLAN_WORK.mkdir(parents=True, exist_ok=True)
    forms = found.manifest.instruction.target
    target = [arg for item in case["target_ids"] for arg in forms[case["target"]].format(id=item).split()]
    with tempfile.TemporaryDirectory(dir=PLAN_WORK) as work:
        skill, out = Path(work) / "skill", str(Path(work) / "analysis")
        copy_skill(found, skill)
        fetched = _script(skill, "ra_fetch.py", *target, "--recorded", str(inputs), "--out", out)
        if fetched.get("mode") == "comparison":
            # The comparison step is one agent; the skill's plan never runs for it.
            return {"mode": "comparison", "groups": [], "helpers": [], "helper_agents": 0, "master_agents": 0,
                    "total_agents": 1}  # fmt: skip
        planned = _script(skill, "ra_plan.py", "--out", out)
        mode = json.loads((Path(out) / "run.json").read_text(encoding="utf-8"))["mode"]
    return {"mode": mode, **{name: planned[name] for name in PLAN_FIELDS}}


def write_plan(found: Plugin, folder: Path, manifest: str | None = None) -> dict:
    """Record the skill's plan for a case's local inputs as its plan.json, stamped with *manifest*
    or else the pointer's; returns it."""
    case = generate.case_facts(folder)
    inputs = manifest or generate.pointer_manifest(folder)
    stamps = {"plan_producer": f"run-analysis@{found.version}", "plan_inputs": inputs}
    plan = plan_facts(found, case, folder / generate.LOCAL_INPUTS) | stamps
    generate.steps(plan)  # refuse a plan no task could be laid out from
    (folder / generate.PLAN).write_text(json.dumps(plan, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return plan


def add_criteria(notes: Path, folder: Path) -> None:
    """Copy the principal's notes on the recorded report into the case as its own rubric rows,
    refused unless every row could be graded beside the shared rubric."""
    bundle, _ = generate.load_bundle(generate.HERE / "bundle.toml")
    PLAN_WORK.mkdir(parents=True, exist_ok=True)
    # Checked in a scratch folder first, so refused notes never touch the case's rows.
    with tempfile.TemporaryDirectory(dir=PLAN_WORK) as trial:
        shutil.copyfile(notes, Path(trial) / generate.CASE_CRITERIA)
        try:
            generate.case_criteria(bundle, Path(trial), generate.load_criteria(bundle))
        except (generate.GenerationError, KeyError, tomllib.TOMLDecodeError) as exc:
            raise SystemExit(f"{notes}: {exc}") from exc
    shutil.copyfile(notes, folder / generate.CASE_CRITERIA)


def input_digest(found: Plugin, target: str, local: Path) -> str | None:
    """The staged input's integrity digest the app takes before a run of *target*
    (`staged_input_digest`), or None when the plugin declares none for it."""
    integrity = found.report.input_integrity
    if integrity is None or integrity.target != target:
        return None
    return staged_input_digest(local / integrity.path, integrity.max_bytes)


def same_target(a: AnalysisTargetSpec, b: AnalysisTargetSpec) -> bool:
    """Whether two analyses read one target, a comparison's sources and baseline included."""
    fields = ("kind", "group_id", "round_id", "job_ids", "analysis_ids", "baseline_analysis_id")
    return all(getattr(a, name) == getattr(b, name) for name in fields)


def replayed(recorded: Analysis | None, *, required: bool) -> Analysis | None:
    """The recorded analysis the case replays: a named `--report` must hold one, while a
    failed `--analysis` (2f4c470b) still gives its target as a case with no oracle."""
    if recorded is not None and getattr(recorded, "skill_overlay_id", None) is not None:
        # An overlay launch records the base version as its producer while running other skill text.
        raise SystemExit(f"analysis {recorded.analysis_id} ran a skill overlay; its report is not that version's")
    if recorded is None or recorded.manifest_digest is not None:
        return recorded
    if required:
        raise SystemExit(f"analysis {recorded.analysis_id} recorded no report")
    return None


def _reader(path: Path) -> Callable[[], IO[bytes]]:
    """An opener for *path* in binary mode, called only when the scan reads the file."""

    def opened() -> IO[bytes]:
        """The file, opened for reading bytes."""
        return path.open("rb")

    return opened


def clear_oracle(out: Path) -> None:
    """Drop an earlier snapshot's recorded report, so the case replays none."""
    (out / generate.REPORT).unlink(missing_ok=True)


def destination(out: Path, prefix: str, path: str) -> Path:
    """Where a staged file under *prefix* is written inside *out*; stops on a path that would land
    outside it, since the pointer and the manifest's paths come from a committed, editable file."""
    target = (out / PurePosixPath(path[len(prefix) :])).resolve()
    if not target.is_relative_to(out.resolve()):
        raise SystemExit(f"staged file {path!r} would be written outside {out}")
    return target


def _ends_first(members: list[dict]) -> list[dict]:
    """*members*, sorted by reward, taken from both ends in turn: lowest, highest, next lowest."""
    taken, left, right = [], 0, len(members) - 1
    while left <= right:
        taken.append(members[left])
        if left < right:
            taken.append(members[right])
        left, right = left + 1, right - 1
    return taken


def trimmed_round(responses: dict[str, dict], keep: int) -> tuple[dict[str, dict], set[str]]:
    """A staged round's *responses* cut to *keep* members, each capability in turn and within one
    its rewards' two ends first, so both outcomes stay; also the kept members' trial ids."""
    (round_key,) = [key for key in responses if key.startswith("/rounds/")]
    found = responses[round_key]

    def reward(member: dict) -> float:
        """The member trial's reward, an unscored trial below every score."""
        value = responses[f"/trials/{member['trial_id']}"].get("reward")
        return -1.0 if value is None else value

    by_capability: dict[str, list[dict]] = {}
    for member in sorted(found["members"], key=lambda m: (reward(m), m["trial_id"])):
        # The primary capability, as `ra_fetch.task_identity` groups a task's attempts.
        capabilities = responses[f"/tasks/{member['task_id']}"].get("capabilities") or []
        primary = next((c["key"] for c in capabilities if c.get("primary")), "")
        by_capability.setdefault(primary, []).append(member)
    queues = [_ends_first(group) for _, group in sorted(by_capability.items())]
    picked: list[dict] = []
    while len(picked) < keep and any(queues):
        for queue in queues:
            if queue and len(picked) < keep:
                picked.append(queue.pop(0))
    ids = {member[name] for member in picked for name in ("job_id", "trial_id", "task_id")}
    # A kept job's other trials stay too: `ra_fetch.job_executions` reads every trial a job lists.
    ids |= {trial for member in picked for trial in responses[f"/jobs/{member['job_id']}"].get("trial_ids", [])}
    kept = {key: value for key, value in responses.items() if key.split("/")[2] in ids}
    kept[round_key] = {**found, "members": [member for member in found["members"] if member in picked]}
    return kept, {member["trial_id"] for member in picked}


async def _write_files(storage: ObjectStorage, manifest_digest: str, prefix: str, out: Path) -> tuple[int, int]:
    """Stream every file under *prefix* of a layer manifest into the folder *out*, emptied
    first; (files, bytes)."""
    entries = decode_layer_manifest(await read_layer_manifest(storage, manifest_digest))
    files = [e for e in entries if e.path.startswith(prefix) and not e.directory]
    # Written beside *out* and moved in whole, so a fetch that fails partway leaves no folder to reuse.
    partial = out.with_name(out.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    for entry in files:
        assert entry.digest is not None and entry.size is not None
        target = destination(partial, prefix, entry.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        reader = await asyncio.to_thread(storage.open_reader, entry.digest, expected_size=entry.size)
        with reader, target.open("wb") as written:
            await asyncio.to_thread(shutil.copyfileobj, reader, written)
    # The job's own step: staging lists its run files, and an older pointer holds them.
    await stage_run_files(storage, partial)
    placed = [path.stat().st_size for path in partial.rglob("*") if path.is_file()]
    shutil.rmtree(out, ignore_errors=True)
    partial.rename(out)
    return len(placed), sum(placed)


async def _stored_inputs(storage: ObjectStorage, manifest_digest: str, prefix: str, local: Path) -> str:
    """The manifest a case's pointer names: *manifest_digest*, or for staging that listed its
    run files, one naming *local*'s scrubbed copies, since an import copies a pointer's leaves."""
    entries = decode_layer_manifest(await read_layer_manifest(storage, manifest_digest))
    listed = f"{prefix}{RUN_FILES_LIST}"
    if all(entry.path != listed for entry in entries):
        return manifest_digest
    leaves = {entry.path: entry for entry in entries if entry.path != listed}
    for file in sorted(path for path in local.rglob("*") if path.is_file()):
        name = f"{prefix}{file.relative_to(local).as_posix()}"
        if name not in leaves:
            leaves[name] = await _stored_leaf(storage, prefix, local, file)
    return (await storage.put_bytes(encode_layer_manifest(tuple(leaves.values())))).digest


async def _stored_leaf(storage: ObjectStorage, prefix: str, local: Path, file: Path) -> LayerEntry:
    """*file*, inside the folder *local*, put in the content store as a manifest leaf under *prefix*."""
    size = file.stat().st_size
    with file.open("rb") as reader:
        stored = await storage.put_stream(reader, size=size)
    return LayerEntry(f"{prefix}{file.relative_to(local).as_posix()}", stored.digest, size)


def write_pointer(out: Path, manifest: str, prefix: str) -> None:
    """Commit the content-store manifest naming a case's staged files, then mark them fetched."""
    (out / generate.POINTER).write_text(f'manifest = "{manifest}"\nprefix = "{prefix}"\n', encoding="utf-8")
    generate.mark_fetched(out)


def write_case_scan(found: Plugin, out: Path, kind: str) -> None:
    """Record what a case's local inputs hold (`scan.json`), with the digest the app takes of them."""
    local = out / generate.LOCAL_INPUTS
    files = sorted(p for p in local.rglob("*") if p.is_file())
    generate.write_scan(out, *generate.scan_files(
        (f.relative_to(local).as_posix(), f.stat().st_size, _reader(f)) for f in files),
        input_digest=input_digest(found, kind, local))  # fmt: skip


async def _write_tar(storage: ObjectStorage, manifest_digest: str, prefix: str, out: Path) -> tuple[int, int]:
    """Stream every file under *prefix* of a layer manifest into a byte-stable *out*; (files, bytes)."""
    entries = decode_layer_manifest(await read_layer_manifest(storage, manifest_digest))
    files = sorted((e for e in entries if e.path.startswith(prefix) and not e.directory), key=lambda e: e.path)
    total = 0
    partial = out.with_name(out.name + ".partial")
    with (
        gzip.GzipFile(partial, "wb", mtime=FIXED_MTIME) as packed,
        tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
        for entry in files:
            assert entry.digest is not None and entry.size is not None
            info = tarfile.TarInfo(str(PurePosixPath(entry.path[len(prefix) :])))
            info.size, info.mtime, info.mode = entry.size, FIXED_MTIME, 0o644
            reader = await asyncio.to_thread(storage.open_reader, entry.digest, expected_size=entry.size)
            with reader:
                await asyncio.to_thread(tar.addfile, info, reader)
            total += entry.size
    shutil.move(partial, out)
    return len(files), total


async def snapshot(
    target: StagingTarget,
    previous: str | None,
    report: str | None,
    out: Path,
    *,
    required: bool = True,
    split: str | None = None,
) -> None:
    """Stage *target* (with *previous*'s recommendations), write the case's archives, facts and
    plan, and with *report* the recorded analysis to replay, which must analyze the same target."""
    root = plugins_root()
    if root is None:
        raise SystemExit("no plugins root: run from the repository with its .env")
    found = plugin("run-analysis", root)
    if previous is not None:
        earlier = await _one(Analysis, Analysis.analysis_id, previous)
        target = StagingTarget(target.spec, target.principal, earlier.analysis_id)
    services = build_services()
    reads = run_reads(services, get_api_settings())
    skill, _ = await stage_plugin_run(target, found, sessionmaker=get_sessionmaker(), reads=reads)
    parts = skill_reference_parts(skill)
    assert parts is not None
    out.mkdir(parents=True, exist_ok=True)
    prefix = f"{parts[1]}/{found.inputs.folder}/"
    # Review note (Codex, PR 950): no sweep root is registered for this manifest. Once imported,
    # the task's `archive_digest` roots a bundle naming the same leaves, so the sweep keeps them;
    # only a run purged and swept between snapshot and first import loses them.
    # The pointer names the staged files in the content store; the local copy serves runs here.
    local = out / generate.LOCAL_INPUTS
    count, size = await _write_files(services.storage, parts[0], prefix, local)
    write_pointer(out, await _stored_inputs(services.storage, parts[0], prefix, local), prefix)
    write_case_scan(found, out, target.spec.kind.value)
    found_report = await _one(Analysis, Analysis.analysis_id, report) if report else None
    if found_report is not None:
        async with get_sessionmaker()() as session:
            theirs = (await staging_target(session, found_report)).spec
        if not same_target(theirs, target.spec):
            raise SystemExit(f"analysis {report} analyzes another target; its report cannot be this case's")
    recorded = replayed(found_report, required=required)
    if recorded is None:
        clear_oracle(out)
    else:
        assert recorded.manifest_digest is not None
        await _write_tar(services.storage, recorded.manifest_digest, "", out / generate.REPORT)
    if split is None and (out / generate.CASE).is_file():
        split = generate.case_facts(out).get("split")
    (out / generate.CASE).write_text(case_toml(target, recorded, split), encoding="utf-8")
    plan = write_plan(found, out)
    print(f"{target.spec.kind.value} previous {target.previous_analysis_id}: {count} files,"
          f" {size} bytes staged, named by {parts[0]}; {plan['total_agents']} agents")  # fmt: skip
    await dispose_engine()


async def fetch_inputs(folder: Path) -> None:
    """Write a snapshotted case's staged files to its local inputs/ by its pointer, changing
    nothing the snapshot committed."""
    pointer = tomllib.loads((folder / generate.POINTER).read_text(encoding="utf-8"))
    storage = build_services().storage
    await _write_files(storage, pointer["manifest"], pointer["prefix"], folder / generate.LOCAL_INPUTS)
    generate.mark_fetched(folder)


async def replan(folder: Path) -> None:
    """Record the plan of a case already snapshotted, fetching its staged files by its pointer
    first when they are not here."""
    root = plugins_root()
    if root is None:
        raise SystemExit("no plugins root: run from the repository with its .env")
    found = plugin("run-analysis", root)
    if not generate.inputs_current(folder):
        await fetch_inputs(folder)
    plan = write_plan(found, folder)
    print(f"{folder.name}: {plan['total_agents']} agents, groups {plan['groups']}")


async def trim(folder: Path, keep: int) -> None:
    """Cut a round case's staged inputs to *keep* members (`trimmed_round`) and record them as its
    new pointer, scan and plan; a later snapshot of the round stages every member again."""
    root = plugins_root()
    if root is None:
        raise SystemExit("no plugins root: run from the repository with its .env")
    found = plugin("run-analysis", root)
    kind = generate.case_facts(folder)["target"]
    if kind != AnalysisTarget.ROUND.value:
        raise SystemExit(f"{folder.name}: --trim cuts a round's members, and this case stages a {kind}")
    if not generate.inputs_current(folder):
        await fetch_inputs(folder)
    # The inputs stop matching the committed pointer here, so a failure below fetches them again.
    (folder / generate.FETCHED).unlink()
    local = folder / generate.LOCAL_INPUTS
    staged = json.loads((local / RESPONSES_FILE).read_text(encoding="utf-8"))
    responses, trials = trimmed_round(staged, keep)
    (local / RESPONSES_FILE).write_text(json.dumps(responses, sort_keys=True), encoding="utf-8")
    every = {m["trial_id"] for key, value in staged.items() if key.startswith("/rounds/") for m in value["members"]}
    for run in [path for path in local.rglob("*") if path.is_dir() and path.name in every - trials]:
        shutil.rmtree(run)
    storage = build_services().storage
    prefix = tomllib.loads((folder / generate.POINTER).read_text(encoding="utf-8"))["prefix"]
    files = sorted(path for path in local.rglob("*") if path.is_file())
    leaves = tuple([await _stored_leaf(storage, prefix, local, file) for file in files])
    manifest = (await storage.put_bytes(encode_layer_manifest(leaves))).digest
    # Planned before the pointer moves: a cut no plan can be laid out from leaves the case as it was.
    plan = write_plan(found, folder, manifest)
    write_case_scan(found, folder, kind)
    write_pointer(folder, manifest, prefix)
    print(f"{folder.name}: {len(trials)} of {len(every)} members kept; {plan['total_agents']} agents")


async def _main(args: argparse.Namespace) -> None:
    """Resolve the target the arguments name, then snapshot it."""
    if args.replan:
        for folder in args.replan:
            await replan(folder)
        return
    if args.trim:
        if args.keep is None or args.keep < 1:
            raise SystemExit("--trim needs --keep, how many of the round's members the case keeps")
        await trim(args.trim, args.keep)
        return
    if args.out is None or not (args.group or args.analysis or args.jobs):
        raise SystemExit("--out and --group, --jobs or --analysis are required, unless --replan")
    if args.jobs:
        target = await jobs_target(args.jobs)
    else:
        target = await (group_target(args.group) if args.group else analysis_target(args.analysis))
    await snapshot(target, args.previous, args.report or args.analysis, args.out, required=args.report is not None,
                   split="holdout" if args.holdout else None)  # fmt: skip
    if args.criteria:
        add_criteria(args.criteria, args.out)


def main() -> None:
    """Parse the command line and write one case's inputs pointer, scan, plan and facts."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--group", help="run group id or unique prefix")
    source.add_argument("--jobs", nargs="+", help="job ids or unique prefixes, all from one submitter")
    source.add_argument("--analysis", help="a recorded analysis whose target to reuse")
    source.add_argument("--replan", type=Path, nargs="+", help="case folders whose plan.json to record")
    source.add_argument("--trim", type=Path, help="a round case folder to cut to --keep of its members")
    parser.add_argument("--keep", type=int, help="with --trim: how many of the round's members the case keeps")
    parser.add_argument("--previous", help="stage this earlier analysis's recommendations")
    parser.add_argument("--report", help="with --group: a recorded analysis of the group to replay")
    parser.add_argument("--criteria", type=Path, help="the principal's notes on the report, as criteria rows")
    parser.add_argument("--holdout", action="store_true", help="label the case: do not tune the skill on it")
    parser.add_argument("--out", type=Path, help="the case folder")
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()
