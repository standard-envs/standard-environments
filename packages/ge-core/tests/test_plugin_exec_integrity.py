"""Trusted input restoration, digest handoff, and bounded report publication."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
from pathlib import Path

import pytest
from test_plugin_exec import (
    REAL_CHECK,
    SIGNED_IN,
    _fake_codex,
    _fake_sandbox,
    _order,
    _run,
    _shipped,
    _staged,
    _with_check,
)

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import skill_reference_parts
from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, decode_layer_manifest
from ge_core.plugin_exec import CredentialKind, run_plugin
from ge_core.run_plugins import publish_skill


async def test_large_metrics_file_is_published_within_its_own_limit(
    tmp_path: Path,
) -> None:
    """Metrics can exceed prose limits while remaining bounded report artifacts."""
    result, _, storage = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then="(out / 'metrics.json').write_text('{}' + ' ' * (3 * 1024 * 1024))\n",
    )
    assert result.exit_code == 0
    assert result.report is not None, result.error
    entries = decode_layer_manifest(await storage.get_bytes(result.report))
    metrics = next((entry for entry in entries if entry.path == "metrics.json"), None)
    assert metrics is not None
    expected = b"{}" + b" " * (3 * 1024 * 1024)
    assert metrics.size == len(expected)
    assert metrics.digest is not None
    assert await storage.get_bytes(metrics.digest) == expected


@pytest.mark.parametrize("prepare", [False, True])
@pytest.mark.parametrize("tamper", ["none", "snapshot", "mode"])
async def test_comparison_final_check_pins_pre_agent_snapshot(
    tmp_path: Path, tamper: str, prepare: bool
) -> None:
    """Writable evidence and matching markers cannot replace the trusted snapshot."""
    storage = LocalFileStorage(tmp_path / "cas")
    found = _with_check(_shipped(), REAL_CHECK, prepare=prepare)
    sources = []
    for identifier, reward in (("a", 0), ("b", 1)):
        sources.append(
            {
                "analysis_id": identifier,
                "manifest_digest": "sha256:" + identifier * 64,
                "files": {
                    "metrics.json": json.dumps(
                        {
                            "schema": 1,
                            "extractor_version": 1,
                            "executions": [
                                {
                                    "task_id": "task",
                                    "task_name": "Task",
                                    "model": "m",
                                    "harness": "codex",
                                    "outcome": "scored",
                                    "reward": reward,
                                }
                            ],
                        }
                    ),
                    "SUMMARY.md": "# Source",
                    "recommendations.json": "{}",
                },
            }
        )
    snapshot = json.dumps({"baseline_analysis_id": "a", "sources": sources}).encode()
    comparison = await storage.put_bytes(snapshot)
    recorded = await storage.put_bytes(b'{"round": "r1"}')
    skill = await publish_skill(
        found,
        storage,
        [
            LayerEntry(
                "comparison.json", comparison.digest, len(snapshot), mode=REGULAR_MODE
            ),
            LayerEntry("recorded/round.json", recorded.digest, 15, mode=REGULAR_MODE),
        ],
    )
    then = (
        "import hashlib\n"
        "sys.path.insert(0, str(skill / 'scripts'))\n"
        "import ra_compare, ra_common\n"
        "ra_compare.prepare(home / 'inputs', out)\n"
        "snapshot = json.loads((out / 'raw/comparison.json').read_text())\n"
        + (
            "metrics = json.loads(snapshot['sources'][1]['files']['metrics.json'])\n"
            "metrics['executions'][0]['reward'] = 0\n"
            "snapshot['sources'][1]['files']['metrics.json'] = json.dumps(metrics)\n"
            "raw = json.dumps(snapshot).encode()\n"
            "(out / 'raw/comparison.json').write_bytes(raw)\n"
            "(home / 'inputs/comparison.json').write_bytes(raw)\n"
            "digest = hashlib.sha256(raw).hexdigest()\n"
            "(home / 'inputs/comparison.sha256').write_text(digest)\n"
            "(out / 'raw/comparison.sha256').write_text(digest)\n"
            if tamper == "snapshot"
            else ""
        )
        + (
            "(out / 'run.json').write_text('{\"mode\": \"jobs\"}')\n"
            if tamper == "mode"
            else ""
        )
        + "fingerprint = ra_common.fingerprint(json.dumps(snapshot, sort_keys=True))\n"
        "stamp = ra_common.marker(fingerprint)\n"
        "(out / 'SUMMARY.md').write_text('# Comparison\\n' + stamp)\n"
    )
    binary, _ = _fake_codex(tmp_path, report=False, then=then)
    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN).model_copy(
            update={"target": "comparison", "target_ids": ("a", "b")}
        ),
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    if tamper == "snapshot" or (tamper == "mode" and not prepare):
        assert result.report is None
        assert result.error and "snapshot" in result.error
    else:
        assert result.error is None
        assert result.report is not None
        entries = decode_layer_manifest(await storage.get_bytes(result.report))
        metrics_entry = next(entry for entry in entries if entry.path == "metrics.json")
        metrics = json.loads(await storage.get_bytes(metrics_entry.digest))
        assert metrics["comparisons"][0]["mean_paired_delta"] == 1


def test_trusted_comparison_snapshot_capture_is_bounded(
    tmp_path: Path, monkeypatch
) -> None:
    """The trusted process refuses oversized snapshots before launching an analyst."""
    from ge_core import plugin_exec

    path = tmp_path / "comparison.json"
    path.write_bytes(b" " * 17)
    with pytest.raises(ValueError, match="input exceeds its byte limit"):
        plugin_exec.staged_input_digest(path, 16)


@pytest.mark.parametrize("tamper", [False, True])
async def test_ordinary_metrics_rebuild_from_cas_not_analyst_evidence(
    tmp_path: Path, tamper: bool, monkeypatch
) -> None:
    """Forged metadata and raw evidence cannot change published metrics."""
    from ge_core import plugin_exec

    real_store = plugin_exec.store_report

    async def checked_store(found, out, storage, material):
        """Verify regenerated facts before publication removes transient evidence."""
        facts = json.loads(next((out / "facts").glob("*/*.json")).read_text())
        measured = facts["executions"][0]["observability"]["metrics"]
        assert measured["input_tokens"]["value"] == 10
        return await real_store(found, out, storage, material)

    monkeypatch.setattr(plugin_exec, "store_report", checked_store)
    storage = LocalFileStorage(tmp_path / "cas")
    found = _with_check(_shipped(), REAL_CHECK, prepare=True)
    world = json.loads((found.folder / "tests/fixtures/world.json").read_text())
    job_id = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2"
    trial_id = "a4af93f9-2c41-4558-b7ae-13764f3b526b"
    task_id = "681cbeea-edb0-49bd-998a-230ae711a6c8"
    responses = {
        path: world[path]
        for path in (f"/jobs/{job_id}", f"/trials/{trial_id}", f"/tasks/{task_id}")
    }
    responses[f"/trials/{trial_id}"].update(
        n_input_tokens=10, n_output_tokens=2, cost_usd=1
    )
    files = {
        "trial/result.json": {"agent_result": {"n_input_tokens": 10, "cost_usd": 1}},
        "trial/agent/trajectory.json": {
            "steps": [
                {
                    "source": "agent",
                    "tool_calls": [{"function_name": "shell", "arguments": {}}],
                }
            ]
        },
        "trial/verifier/reward.json": {"recall": 0.5, "findings": 2},
        "trial/verifier/reward-details.json": {
            "recall": {"criteria": [{"id": "a", "value": 1}, {"id": "b", "value": 0}]}
        },
    }
    entries = []
    listing = []
    for path, value in files.items():
        raw = json.dumps(value).encode()
        blob = await storage.put_bytes(raw)
        entries.append(
            LayerEntry(
                f"files/{trial_id}/{path}", blob.digest, len(raw), mode=REGULAR_MODE
            )
        )
        listing.append({"path": path, "size_bytes": len(raw), "downloadable": True})
    responses[f"/trials/{trial_id}/files"] = {
        "files": listing,
        "truncated": False,
        "directories": [],
    }
    for path, raw in (
        ("responses.json", json.dumps(responses).encode()),
        ("recorded/round.json", b'{"round": "r1"}'),
        # Staged as production does; run-analysis 0.21.0 no longer reads it.
        (
            "previous-recommendations.json",
            b'{"source_analysis_id": "original", "suggestions": []}',
        ),
    ):
        blob = await storage.put_bytes(raw)
        entries.append(LayerEntry(path, blob.digest, len(raw), mode=REGULAR_MODE))
    skill = await publish_skill(found, storage, entries)
    then = (
        "sys.path.insert(0, str(skill / 'scripts'))\n"
        "import ra_fetch, ra_common, ra_report, ra_plan\n"
        f"assert ra_fetch.main(['--job', {job_id!r}, '--recorded', "
        f"str(home / 'inputs'), '--out', str(out)]) == 0\n"
        "assert ra_plan.main(['--out', str(out)]) == 0\n"
        "facts_path = next((out / 'facts').glob('*/*.json'))\n"
        "index = ra_common.load_index(out)\n"
        "execution = index['executions'][0]\n"
        "unit = next(u for u in ra_common.units(index).values() "
        "if u['executions'][0]['execution_id'] == execution['execution_id'])\n"
        "entry = {'execution_id': execution['execution_id'], "
        "'error_type': None, 'error_reason': '', 'failure_mode': '', "
        "'own_score': None, 'failures': [], 'grader': {'rating': None, 'missed': []}, "
        "'issues': []}\n"
        "entry['observations'] = [{'kind': 'usage', "
        "'finding': 'Recorded input usage', 'basis': 'observed', "
        "'evidence': [{'path': facts_path.relative_to(out).as_posix(), "
        "'locator': '/executions/0/observability/metrics/input_tokens'}]}]\n"
        "summary = {'task_id': unit['task_id'], "
        "'configuration': unit['configuration'], "
        "'attempts': [e['execution_id'] for e in unit['executions']], "
        "'what_changed': '', 'realism': []}\n"
        "first = unit['executions'][0]\n"
        "for path, block in ((ra_common.attempt_path(index, unit, first), entry), "
        "(ra_common.summary_path(index, unit), summary)):\n"
        "    ra_common.write_text(out / path, "
        "'```json\\n' + json.dumps(block) + '\\n```\\n')\n"
        + (
            "facts_path.write_text('{}')\n"
            "execution.update(reward=0, tokens_in=999, cost_usd=999)\n"
            "ra_common.write_json(out / 'run.json', index)\n"
            "raw = out / execution['files']['dir'] / 'trial'\n"
            "ra_common.write_json(raw / 'result.json', "
            "{'agent_result': {'n_input_tokens': 999, 'cost_usd': 999}})\n"
            "ra_common.write_json(raw / 'agent/trajectory.json', {'steps': []})\n"
            "ra_common.write_json(raw / 'verifier/reward.json', {'recall': 1, "
            "'findings': 1})\n"
            "ra_common.write_json(raw / 'verifier/reward-details.json', "
            "{'recall': {'criteria': [{'id': 'forged', 'value': 1}]}})\n"
            "(home / 'inputs/responses.json').write_text('{}')\n"
            if tamper
            else ""
        )
        + "assert ra_report.main(['finish', '--out', str(out)]) == 0\n"
        + (
            "(skill / 'scripts/ra_restore.py').write_text('raise SystemExit(99)')\n"
            if tamper
            else ""
        )
    )
    binary, _ = _fake_codex(tmp_path, report=False, then=then)
    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN).model_copy(
            update={"target": "jobs", "target_ids": (job_id,)}
        ),
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    assert result.error is None, result.error
    assert result.report is not None
    report_entries = decode_layer_manifest(await storage.get_bytes(result.report))
    metrics_entry = next(
        entry for entry in report_entries if entry.path == "metrics.json"
    )
    metrics = json.loads(await storage.get_bytes(metrics_entry.digest))["executions"][0]
    previous_entry = next(
        entry for entry in report_entries if entry.path == "recommendations.json"
    )
    recommendations = json.loads(await storage.get_bytes(previous_entry.digest))
    assert recommendations == {"schema": 1, "suggestions": [], "verdicts": []}
    assert metrics["reward"] == 1
    assert metrics["metrics"]["input_tokens"]["value"] == 10
    assert metrics["metrics"]["cost_usd"]["value"] == 1
    assert metrics["metrics"]["tool_calls"]["value"] == 1
    assert metrics["metrics"]["key_precision"]["value"] == 0.5


async def test_failed_trusted_preparation_never_publishes(tmp_path: Path) -> None:
    """A successful analyst and final check cannot override failed preparation."""
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    report = found.report.model_copy(
        update={
            "check": (sys.executable, "-c", "pass"),
            "prepare_check": (sys.executable, "-c", "raise SystemExit(3)"),
        }
    )
    found = dataclasses.replace(
        found, manifest=found.manifest.model_copy(update={"report": report})
    )
    binary, _ = _fake_codex(tmp_path)
    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN),
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    assert result.report is None
    assert "trusted preparation refused" in (result.error or "")
    assert not list((tmp_path / "work").glob("ge-plugin-verified-*"))


def test_trusted_report_copy_breaks_hardlinks_and_ignores_symlinks(
    tmp_path: Path,
) -> None:
    """Copied narratives cannot alias an analyst or external file."""
    from ge_core.plugin_exec import copy_check_report

    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("original")
    (source / "SUMMARY.md").hardlink_to(outside)
    (source / "run.json").symlink_to(outside)
    (source / "sections").symlink_to(tmp_path, target_is_directory=True)
    destination = tmp_path / "verified"
    copy_check_report(_shipped(), source, destination, ())
    assert (destination / "SUMMARY.md").read_text() == "original"
    outside.write_text("changed")
    assert (destination / "SUMMARY.md").read_text() == "original"
    assert not (destination / "run.json").exists()
    assert not (destination / "sections").exists()


async def test_cancelled_preparation_stops_process_before_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    """Cancelling trusted preparation kills and reaps its sandbox process."""
    from ge_core import plugin_exec

    entered = asyncio.Event()
    stopped = asyncio.Event()

    class Process:
        """A blocked process whose wait completes only after it is killed."""

        def kill(self) -> None:
            """Release the process wait."""
            stopped.set()

        async def wait(self) -> int:
            """Notify the test after process creation, then await termination."""
            entered.set()
            await stopped.wait()
            return -9

    async def spawn(*args, **kwargs):
        """Replace only the subprocess boundary."""
        return Process()

    monkeypatch.setattr(plugin_exec.asyncio, "create_subprocess_exec", spawn)
    home = tmp_path / "home"
    home.mkdir()
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    task = asyncio.create_task(
        plugin_exec.final_check(
            _with_check(found, REAL_CHECK, prepare=True),
            storage=storage,
            skill=skill_reference_parts(skill) or ("", ""),
            home=home,
            out=home / "analysis",
            env={},
            launcher=Path("unused"),
            logs=tmp_path,
            preparation_fields={"order": "unused", "inputs": "unused"},
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()


async def test_declared_input_digest_is_pinned_for_noncomparison_target(
    tmp_path: Path,
) -> None:
    """A declared digest stays pinned despite later input tampering."""
    import hashlib

    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    report_data = found.report.model_dump()
    report_data.update(
        prepare_check=(),
        check=(
            sys.executable,
            "-c",
            "import os,sys; "
            "sys.exit(os.environ.get('GE_EXAMPLE_SHA256') != sys.argv[1])",
            hashlib.sha256(b'{"round": "r1"}').hexdigest(),
        ),
        input_integrity={
            "target": "jobs",
            "path": "recorded/round.json",
            "max_bytes": 1024,
            "environment_variable": "GE_EXAMPLE_SHA256",
        },
    )
    report = type(found.report).model_validate(report_data)
    found = dataclasses.replace(
        found, manifest=found.manifest.model_copy(update={"report": report})
    )
    binary, _ = _fake_codex(
        tmp_path, then="(home / 'inputs/recorded/round.json').write_text('forged')\n"
    )
    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN).model_copy(update={"target": "jobs"}),
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    assert result.report is not None, result.error


@pytest.mark.parametrize(
    "change",
    [
        {"path": "../secret"},
        {"path": "/secret"},
        {"path": "a//b"},
        {"path": "a/./b"},
        {"path": "a\\b"},
        {"path": "bad\x00file"},
        {"environment_variable": "PATH"},
        {"environment_variable": "PYTHONPATH"},
        {"max_bytes": 0},
        {"max_bytes": -1},
        {"max_bytes": True},
        {"target": "unknown"},
    ],
)
def test_unsafe_input_integrity_declarations_are_refused(change: dict) -> None:
    """Declarations cannot escape inputs or disable process safety."""
    from pydantic import ValidationError

    from ge_core.run_plugins import InputIntegritySpec

    declaration = {
        "target": "jobs",
        "path": "safe/input.json",
        "max_bytes": 1024,
        "environment_variable": "GE_EXAMPLE_SHA256",
    }
    with pytest.raises(ValidationError):
        InputIntegritySpec.model_validate({**declaration, **change})


def test_input_integrity_requires_check_and_supported_target() -> None:
    """No declared digest can silently skip its consumer or target."""
    from pydantic import ValidationError

    from ge_core.run_plugins import PluginManifest, ReportSpec

    found = _shipped()
    with pytest.raises(ValidationError, match="requires a final check"):
        ReportSpec.model_validate(
            {**found.report.model_dump(), "check": (), "prepare_check": ()}
        )
    with pytest.raises(ValidationError, match="not supported"):
        PluginManifest.model_validate(
            {**found.manifest.model_dump(), "targets": ["jobs"]}
        )


async def test_final_check_reads_the_revision_the_agent_ran(tmp_path: Path) -> None:
    """A Prompts revision's prose reaches the trusted check; changed code does not."""
    from ge_core import plugin_exec
    from ge_core.layer_manifest import encode_layer_manifest

    storage = LocalFileStorage(tmp_path / "cas")
    found = _shipped()
    digest, name = skill_reference_parts(await publish_skill(found, storage)) or (
        "",
        "",
    )
    revised = {"failure-analysis/METHOD.md": b"REVISED", "scripts/ra_common.py": b"X"}
    entries = []
    for entry in decode_layer_manifest(await storage.get_bytes(digest)):
        body = revised.get(entry.path.removeprefix(f"{name}/"))
        if body is not None:
            stored = await storage.put_bytes(body)
            entry = dataclasses.replace(entry, digest=stored.digest, size=len(body))
        entries.append(entry)
    overlay = await storage.put_bytes(encode_layer_manifest(entries))
    (tmp_path / "bin").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    seen = (
        "import pathlib, sys; d = pathlib.Path(sys.argv[1]); "
        "sys.exit((d / 'failure-analysis/METHOD.md').read_bytes() != b'REVISED' "
        "or (d / 'scripts/ra_common.py').read_bytes() == b'X')"
    )
    failed = await plugin_exec.final_check(
        _with_check(found, (sys.executable, "-c", seen, "{skill_dir}")),
        storage=storage,
        skill=(overlay.digest, name),
        home=home,
        out=home / "analysis",
        env={},
        launcher=_fake_sandbox(tmp_path),
        logs=tmp_path,
    )
    assert failed is None
