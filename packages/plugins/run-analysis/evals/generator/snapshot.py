"""A case's frozen inputs: what GE Analyze stages for one run group, named in the content store.

Runs the app's own staging (`ge_api.plugin_inputs.stage_plugin_run`) for a target, as the
principal the app would read it as, so the case holds exactly what the plugin reads in production.
The target is a recorded analysis's (its launcher reads it, and its report becomes the case's
solution) or a run group's (its submitter reads it; `--report` names a recorded analysis of that
group to replay); `--previous` stages an earlier analysis's recommendations, which the app allows
only for a different run group. Run once per case from a checkout holding the root `.env`. It
writes the pointer to the staged files (`inputs.cas.toml`), what they hold (`scan.json`) and
`case.toml`, all committed, plus the files themselves in `inputs/` for local runs (gitignored).

    uv run python packages/plugins/run-analysis/evals/generator/snapshot.py \
        --analysis 183ea869 --out packages/plugins/run-analysis/evals/generator/cases/<slug>
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import shutil
import tarfile
from pathlib import Path, PurePosixPath

import generate
import sqlalchemy as sa

from ge_api.analysis_targets import AnalysisTarget
from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.db.tables import Analysis, RunGroup, User
from ge_api.plugin_inputs import StagingTarget, run_reads, stage_plugin_run, staging_target
from ge_api.services.analyses import AnalysisTargetSpec
from ge_api.settings import get_api_settings
from ge_core.adapters.factory import build_services
from ge_core.bundle import skill_reference_parts
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest
from ge_core.plugin_exec import staged_input_digest
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import Plugin, plugin, plugins_root

#: The recorded report's archive inside a case folder; `generate.py` reads it.
REPORT_ARCHIVE = "report.tar.gz"
#: The case's machine facts, written beside the pointer.
CASE_FILE = "case.toml"
#: Every archive member gets this time and mode, so a snapshot is byte-stable.
FIXED_MTIME = 946684800


async def _one(model, column, prefix: str):
    """The one row of *model* whose id *column* starts with *prefix*."""
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(sa.select(model).where(sa.cast(column, sa.String).like(f"{prefix}%")))).all()
    if len(rows) != 1:
        raise SystemExit(f"{len(rows)} {model.__name__} rows start with {prefix!r}; give more of the id")
    return rows[0]


async def group_target(prefix: str) -> StagingTarget:
    """A run group's target, read as its submitter, as the app reads a launcher's own run."""
    group = await _one(RunGroup, RunGroup.group_id, prefix)
    async with get_sessionmaker()() as session:
        role = await session.scalar(sa.select(User.role).where(User.user_id == group.submitted_by))
    spec = AnalysisTargetSpec(kind=AnalysisTarget.RUN_GROUP, group_id=group.group_id)
    return StagingTarget(spec, Principal(user_id=group.submitted_by, role=role or Role.CONTRIBUTOR))


async def analysis_target(prefix: str) -> StagingTarget:
    """A recorded analysis's own target and launcher."""
    analysis = await _one(Analysis, Analysis.analysis_id, prefix)
    async with get_sessionmaker()() as session:
        return await staging_target(session, analysis)


def case_toml(target: StagingTarget, report: Analysis | None) -> str:
    """The case's machine facts: the target the analyst is given and what was staged with it."""
    spec = target.spec
    if spec.kind is AnalysisTarget.JOBS:
        ids = [str(job_id) for job_id in spec.job_ids]
    elif spec.kind is AnalysisTarget.COMPARISON:
        # The worker names a comparison by the comparison analysis itself (`_target_ids`).
        if report is None:
            raise SystemExit("a comparison case is snapshotted from its analysis: --analysis")
        ids = [str(report.analysis_id)]
    else:
        ids = [str(spec.group_id if spec.kind is AnalysisTarget.RUN_GROUP else spec.round_id)]
    previous = target.previous_analysis_id
    lines = [
        "# Written by snapshot.py beside inputs.cas.toml and scan.json; regenerate them together.",
        f'target = "{spec.kind.value}"',
        "target_ids = [" + ", ".join(f'"{i}"' for i in ids) + "]",
        f'previous = "{previous}"' if previous else "# previous: none staged",
    ]
    if report is not None:
        lines.append(f'report = "{report.analysis_id}"  # {report.producer}, {report.agent} {report.model}')
    return "\n".join(lines) + "\n"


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
    if recorded is None or recorded.manifest_digest is not None:
        return recorded
    if required:
        raise SystemExit(f"analysis {recorded.analysis_id} recorded no report")
    return None


def clear_oracle(out: Path) -> None:
    """Drop an earlier snapshot's recorded report, so the case replays none."""
    (out / REPORT_ARCHIVE).unlink(missing_ok=True)


async def _write_files(storage: ObjectStorage, manifest_digest: str, prefix: str, out: Path) -> tuple[int, int]:
    """Stream every file under *prefix* of a layer manifest into the folder *out*, emptied
    first; (files, bytes)."""
    entries = decode_layer_manifest(await read_layer_manifest(storage, manifest_digest))
    files = [e for e in entries if e.path.startswith(prefix) and not e.directory]
    shutil.rmtree(out, ignore_errors=True)
    total = 0
    for entry in files:
        assert entry.digest is not None and entry.size is not None
        target = out / PurePosixPath(entry.path[len(prefix) :])
        target.parent.mkdir(parents=True, exist_ok=True)
        reader = await asyncio.to_thread(storage.open_reader, entry.digest, expected_size=entry.size)
        with reader, target.open("wb") as written:
            await asyncio.to_thread(shutil.copyfileobj, reader, written)
        total += entry.size
    return len(files), total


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
    target: StagingTarget, previous: str | None, report: str | None, out: Path, *, required: bool = True
) -> None:
    """Stage *target* (with *previous*'s recommendations), write the case's archives and facts,
    and with *report* the recorded analysis to replay, which must analyze the same target."""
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
    (out / generate.POINTER).write_text(f'manifest = "{parts[0]}"\nprefix = "{prefix}"\n', encoding="utf-8")
    local = out / generate.LOCAL_INPUTS
    count, size = await _write_files(services.storage, parts[0], prefix, local)
    files = sorted(p for p in local.rglob("*") if p.is_file())
    generate.write_scan(out, *generate.scan_files(
        (f.relative_to(local).as_posix(), f.stat().st_size, f.open) for f in files),
        input_digest=input_digest(found, target.spec.kind.value, local))  # fmt: skip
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
        await _write_tar(services.storage, recorded.manifest_digest, "", out / REPORT_ARCHIVE)
    (out / CASE_FILE).write_text(case_toml(target, recorded), encoding="utf-8")
    print(f"{target.spec.kind.value} previous {target.previous_analysis_id}: {count} files,"
          f" {size} bytes staged, named by {parts[0]}")  # fmt: skip
    await dispose_engine()


async def _main(args: argparse.Namespace) -> None:
    """Resolve the target the arguments name, then snapshot it."""
    target = await (group_target(args.group) if args.group else analysis_target(args.analysis))
    await snapshot(target, args.previous, args.report or args.analysis, args.out, required=args.report is not None)


def main() -> None:
    """Parse the command line and write one case's inputs pointer, scan and facts."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--group", help="run group id or unique prefix")
    source.add_argument("--analysis", help="a recorded analysis whose target to reuse")
    parser.add_argument("--previous", help="stage this earlier analysis's recommendations")
    parser.add_argument("--report", help="with --group: a recorded analysis of the group to replay")
    parser.add_argument("--out", type=Path, required=True, help="the case folder")
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()
