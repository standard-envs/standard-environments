"""Read-only inventory of accepted historical CLI run evidence."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import ge_api.services.cli_run_artifacts as cli_run_artifacts
from ge_api.services.cli_run_artifact_storage import store_cli_trial_artifacts
from ge_api.services.cli_run_artifacts import (
    DatasetPublicationTarget,
    _heredoc_analysis_content,
    inventory_cli_runs,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest


def _catalog(root: Path, *, readiness: str = "runnable") -> Path:
    catalog_root = root / "catalog"
    dataset_root = catalog_root / "example"
    dataset_root.mkdir(parents=True)
    (catalog_root / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "datasets": [
                    {
                        "apps": [],
                        "family": "example",
                        "id": "example/benchmark",
                        "images": [],
                        "manifest_path": "example/tasks/dataset.toml",
                        "path": "example",
                        "readiness": readiness,
                        "source": {"id": "example/source", "revision": "v1"},
                        "task_count": 3,
                        "task_index": "example/task-index.json",
                        "tasks_path": "example/tasks",
                    }
                ],
            }
        )
    )
    return catalog_root


def _lock(task_name: str, marker: str) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "task": {
            "name": task_name,
            "type": "local",
            "digest": f"sha256:{marker * 64}",
        },
    }


def _job_result(job_id: UUID, count: int) -> dict[str, object]:
    return {
        "id": str(job_id),
        "n_total_trials": count,
        "stats": {
            "n_completed_trials": count,
            "n_errored_trials": 0,
            "n_running_trials": 0,
            "n_pending_trials": 0,
            "n_cancelled_trials": 0,
            "n_retries": 0,
        },
    }


def _write_trial(
    job_dir: Path,
    *,
    trial_id: UUID,
    trial_name: str,
    task_name: str,
    marker: str,
) -> None:
    trial_dir = job_dir / trial_name
    trial_dir.mkdir(parents=True)
    (trial_dir / "result.json").write_text(
        json.dumps(
            {
                "id": str(trial_id),
                "task_name": task_name,
                "trial_name": trial_name,
                "agent_info": {
                    "name": "codex",
                    "model_info": {"name": "gpt-5.5", "provider": "openai"},
                },
                "verifier_result": {"rewards": {"reward": 1.0}},
                "exception_info": None,
            }
        )
    )
    (trial_dir / "lock.json").write_text(json.dumps(_lock(task_name, marker)))


def _write_analysis_candidate(
    analysis_dir: Path,
    *,
    trial_name: str,
    target_trial_name: str,
    report: dict[str, object],
    marker: str,
    finished_at: str | None,
    exception_info: dict[str, str] | None = None,
) -> None:
    _write_trial(
        analysis_dir,
        trial_id=uuid4(),
        trial_name=trial_name,
        task_name=f"analyze-{target_trial_name}",
        marker=marker,
    )
    result_path = analysis_dir / trial_name / "result.json"
    result = json.loads(result_path.read_text())
    result["finished_at"] = finished_at
    result["exception_info"] = exception_info
    result_path.write_text(json.dumps(result))
    artifact = analysis_dir / trial_name / "artifacts/analysis.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps({key: value for key, value in report.items() if key != "trial_name"})
    )


def _write_analysis_attempt(
    analysis_dir: Path,
    *,
    trial_name: str,
    target_trial_name: str,
    summary: str,
    marker: str,
    finished_at: str | None,
    exception_info: dict[str, str] | None = None,
) -> dict[str, object]:
    report = {
        "trial_name": target_trial_name,
        "summary": summary,
        "checks": {
            "reward_hacking": {
                "outcome": "pass",
                "explanation": summary,
            }
        },
    }
    _write_analysis_candidate(
        analysis_dir,
        trial_name=trial_name,
        target_trial_name=target_trial_name,
        report=report,
        marker=marker,
        finished_at=finished_at,
        exception_info=exception_info,
    )
    return report


def _set_analysis_finished_at(
    analysis_dir: Path, trial_name: str, finished_at: str
) -> None:
    result_path = analysis_dir / trial_name / "result.json"
    result = json.loads(result_path.read_text())
    result["finished_at"] = finished_at
    result_path.write_text(json.dumps(result))


def _legacy_analysis_write(report: dict[str, object]) -> dict[str, object]:
    return {
        "steps": [
            {
                "source": "agent",
                "tool_calls": [
                    {
                        "function_name": "write_to_file",
                        "arguments": {
                            "TargetFile": "/app/analysis.json",
                            "CodeContent": json.dumps(report),
                        },
                    }
                ],
            }
        ]
    }


def _legacy_claude_analysis_write(report: dict[str, object]) -> dict[str, object]:
    return {
        "steps": [
            {
                "source": "agent",
                "tool_calls": [
                    {
                        "function_name": "Write",
                        "arguments": {
                            "file_path": "/app/analysis.json",
                            "content": json.dumps(report),
                        },
                    }
                ],
            }
        ]
    }


def _legacy_heredoc_analysis_write(
    command: str,
    report: dict[str, object],
    *,
    outcome: str | None = "The command exited with code 0.",
) -> dict[str, object]:
    """A trajectory whose analyzer wrote the report with the `command` template."""
    body = json.dumps(report, indent=2)
    step: dict[str, object] = {
        "source": "agent",
        "tool_calls": [
            {
                "tool_call_id": "call_1",
                "function_name": "run_command",
                "arguments": {"CommandLine": command.format(body=body)},
            }
        ],
    }
    if outcome is not None:
        step["observation"] = {
            "results": [{"source_call_id": "call_1", "content": outcome}]
        }
    return {"steps": [step]}


def _legacy_view_file_read(
    report: dict[str, object],
    *,
    shown: int | None = None,
    call_id: str = "call_1",
    size_delta: int = 0,
) -> dict[str, object]:
    """A trajectory in which the analyzer only read the report back with `view_file`."""
    lines = json.dumps(report, indent=2).split("\n")
    total = len(lines)
    numbered = "\n".join(f"{n}: {line}" for n, line in enumerate(lines, start=1))
    size = len(json.dumps(report, indent=2).encode()) + size_delta
    content = (
        "Created At: 2026-08-29T13:01:31Z\nFile Path: `file:///app/analysis.json`\n"
        f"Total Lines: {total}\nTotal Bytes: {size}\n"
        f"Showing lines 1 to {shown or total}\n"
        "The following code has been modified to include a line number before every "
        f"line, in the format: <line_number>: <original_line>.\n{numbered}\n"
    )
    return {
        "steps": [
            {
                "source": "agent",
                "tool_calls": [
                    {
                        "tool_call_id": "call_1",
                        "function_name": "view_file",
                        "arguments": {"AbsolutePath": "/app/analysis.json"},
                    }
                ],
                "observation": {
                    "results": [{"source_call_id": call_id, "content": content}]
                },
            }
        ]
    }


def _accepted_evidence(root: Path) -> tuple[Path, Path, list[UUID], str]:
    catalog_root = _catalog(root)
    jobs_root = root / "jobs"
    source_ref = "jobs/example/source/run-1"
    analysis_ref = "jobs/example/analyze/run-1"
    source_dir = jobs_root / "example/source/run-1"
    analysis_dir = jobs_root / "example/analyze/run-1"
    source_dir.mkdir(parents=True)
    analysis_dir.mkdir(parents=True)

    source_job_id = uuid4()
    analysis_job_id = uuid4()
    source_trials: list[UUID] = []
    analysis_results: list[dict[str, object]] = []
    for ordinal, marker in enumerate(("a", "b", "c")):
        source_trial_id = uuid4()
        source_trials.append(source_trial_id)
        source_trial_name = f"task-{marker}__trial"
        task_name = f"example/task-{marker}"
        _write_trial(
            source_dir,
            trial_id=source_trial_id,
            trial_name=source_trial_name,
            task_name=task_name,
            marker=marker,
        )
        report = {
            "trial_name": source_trial_name,
            "summary": f"analysis {marker}",
            "checks": {
                "reward_hacking": {
                    "outcome": "pass",
                    "explanation": "legitimate work",
                }
            },
        }
        (source_dir / source_trial_name / "analysis.json").write_text(
            json.dumps(report)
        )
        analysis_results.append(report)

        analysis_trial_name = f"analysis-{ordinal}"
        _write_trial(
            analysis_dir,
            trial_id=uuid4(),
            trial_name=analysis_trial_name,
            task_name=f"analyze-{source_trial_name}",
            marker=str(ordinal + 1),
        )
        artifact = analysis_dir / analysis_trial_name / "artifacts/analysis.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text(
            json.dumps(
                {key: value for key, value in report.items() if key != "trial_name"}
            )
        )

    (source_dir / "result.json").write_text(json.dumps(_job_result(source_job_id, 3)))
    (analysis_dir / "result.json").write_text(
        json.dumps(_job_result(analysis_job_id, 3))
    )
    (analysis_dir / "analysis.json").write_text(
        json.dumps({"results": analysis_results})
    )
    verification = {
        "schema_version": 2,
        "runs": [
            {
                "run_id": "accepted-run",
                "kind": "real_agent",
                "job": source_ref,
                "analyze_job": analysis_ref,
                "trials": [
                    {"trial_name": f"task-{marker}__trial", "task_id": f"task-{marker}"}
                    for marker in ("a", "b", "c")
                ],
            }
        ],
    }
    (catalog_root / "example/verification.json").write_text(json.dumps(verification))
    return catalog_root, jobs_root, source_trials, source_ref


def _update_catalog(
    catalog_root: Path,
    *,
    schema_version: str | None = None,
    task_count: int | None = None,
    admission: dict[str, str] | None = None,
) -> None:
    path = catalog_root / "catalog.json"
    catalog = json.loads(path.read_text())
    if schema_version is not None:
        catalog["schema_version"] = schema_version
    dataset = catalog["datasets"][0]
    if task_count is not None:
        dataset["task_count"] = task_count
    if admission is not None:
        dataset["admission"] = admission
    path.write_text(json.dumps(catalog))


def test_inventory_pairs_three_exact_source_and_analysis_trials(tmp_path: Path) -> None:
    catalog_root, jobs_root, source_trial_ids, _ = _accepted_evidence(tmp_path)

    inventory = inventory_cli_runs(
        catalog_root,
        jobs_root,
        dataset_ids=("example/benchmark",),
        run_ids={},
    )

    assert len(inventory.datasets) == 1
    dataset = inventory.datasets[0]
    assert dataset.catalog_dataset_id == "example/benchmark"
    assert dataset.verification_run_id == "accepted-run"
    assert [trial.source_trial_id for trial in dataset.trials] == source_trial_ids
    assert [trial.task_name for trial in dataset.trials] == [
        "example/task-a",
        "example/task-b",
        "example/task-c",
    ]
    assert [trial.source_task_id_hint for trial in dataset.trials] == [
        "task-a",
        "task-b",
        "task-c",
    ]
    assert [trial.analysis.target_trial_name for trial in dataset.trials] == [
        trial.trial_name for trial in dataset.trials
    ]
    assert all(trial.job_digest.startswith("sha256:") for trial in dataset.trials)
    assert all(trial.source_job_dir.is_dir() for trial in dataset.trials)
    assert all(trial.source_trial_dir.is_dir() for trial in dataset.trials)
    assert all(trial.analysis.source_job_dir.is_dir() for trial in dataset.trials)
    assert all(trial.analysis.source_trial_dir.is_dir() for trial in dataset.trials)
    assert all(
        trial.analysis.report_digest.startswith("sha256:") for trial in dataset.trials
    )
    assert inventory.issues == ()


def test_inventory_links_legacy_aggregate_to_exact_analyzer_trajectory(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate = json.loads((analysis_dir / "analysis.json").read_text())
    reports = {report["trial_name"]: report for report in aggregate["results"]}
    for ordinal, marker in enumerate(("a", "b", "c")):
        source_trial_name = f"task-{marker}__trial"
        candidate_dir = analysis_dir / f"analysis-{ordinal}"
        (candidate_dir / "artifacts/analysis.json").unlink()
        trajectory = _legacy_analysis_write(
            {
                key: value
                for key, value in reports[source_trial_name].items()
                if key != "trial_name"
            }
        )
        (candidate_dir / "agent").mkdir()
        (candidate_dir / "agent/trajectory.json").write_text(json.dumps(trajectory))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert [trial.analysis.source_trial_dir.name for trial in dataset.trials] == [
        "analysis-0",
        "analysis-1",
        "analysis-2",
    ]
    assert inventory.issues == ()


_HEREDOC_FORMS = {
    "redirect_after": "cat << 'EOF' > /app/analysis.json\n{body}\nEOF",
    "redirect_before": "cat > /app/analysis.json << 'ENDJSON'\n{body}\nENDJSON\n",
    "double_quoted": 'cat << "EOF" > /app/analysis.json\n{body}\nEOF',
    "backslash": "cat << \\EOF > /app/analysis.json\n{body}\nEOF",
}


@pytest.mark.parametrize("form", sorted(_HEREDOC_FORMS))
def test_inventory_links_quoted_heredoc_write_to_exact_analyzer_trajectory(
    tmp_path: Path, form: str
) -> None:
    """A quoted-heredoc write is bound to the aggregate in either operand order."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(
            _legacy_heredoc_analysis_write(
                _HEREDOC_FORMS[form],
                {key: value for key, value in report.items() if key != "trial_name"},
            )
        )
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert inventory.issues == ()


@pytest.mark.parametrize(
    "command",
    [
        # An unquoted delimiter lets the shell expand the body.
        "cat << EOF > /app/analysis.json\n{body}\nEOF",
        # Anything after the heredoc may rewrite the file.
        "cat << 'EOF' > /app/analysis.json\n{body}\nEOF\nrm /app/analysis.json\nEOF",
        # Another target is not the analyzer's declared output.
        "cat << 'EOF' > /tmp/analysis.json\n{body}\nEOF",
        # A newline ends the command, so the redirect is body text or a later command.
        "cat << 'EOF'\n> /app/analysis.json\n{body}\nEOF",
        "cat > /app/analysis.json\n<< 'EOF'\n{body}\nEOF",
        # The shell closes a heredoc only on a line that is exactly the delimiter.
        "cat << 'EOF' > /app/analysis.json\n{body}\nEOF ",
        "cat << 'EOF' > /app/analysis.json\n{body}\nEOF\t\n",
        # A similar-looking path is not the declared output.
        "cat << 'EOF' > /app/analysis_json\n{body}\nEOF",
        # Appending does not replace the file.
        "cat << 'EOF' >> /app/analysis.json\n{body}\nEOF",
    ],
)
def test_heredoc_that_does_not_prove_the_file_is_quarantined(
    tmp_path: Path, command: str
) -> None:
    """Heredocs a shell would not run whole prove nothing and are quarantined."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(
            _legacy_heredoc_analysis_write(
                command,
                {key: value for key, value in report.items() if key != "trial_name"},
            )
        )
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


def test_inventory_links_a_complete_view_file_readback_to_the_aggregate(
    tmp_path: Path,
) -> None:
    """A complete view_file read-back is bound to the aggregate."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(
            _legacy_view_file_read(
                {key: value for key, value in report.items() if key != "trial_name"}
            )
        )
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert inventory.issues == ()


@pytest.mark.parametrize(
    "variant",
    ["partial", "other_call", "renumbered", "short_bytes", "long_bytes", "extra_line"],
)
def test_view_file_readback_that_is_not_the_whole_file_is_quarantined(
    tmp_path: Path, variant: str
) -> None:
    """A partial, misnumbered, mismatched or over-long read-back is quarantined."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    body = {key: value for key, value in report.items() if key != "trial_name"}
    trajectory = _legacy_view_file_read(
        body,
        shown=3 if variant == "partial" else None,
        call_id="call_2" if variant == "other_call" else "call_1",
        size_delta={"short_bytes": -5, "long_bytes": 5}.get(variant, 0),
    )
    if variant == "extra_line":
        result = trajectory["steps"][0]["observation"]["results"][0]
        lines = json.dumps(body, indent=2).split("\n")
        result["content"] += f"{len(lines) + 1}: one more line\n"
    if variant == "renumbered":
        result = trajectory["steps"][0]["observation"]["results"][0]
        result["content"] = result["content"].replace("\n2: ", "\n3: ", 1)
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps(trajectory))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


@pytest.mark.parametrize(("rewritten_last", "proven"), [(True, False), (False, True)])
def test_only_the_last_proven_write_binds_the_analysis(
    tmp_path: Path, rewritten_last: bool, proven: bool
) -> None:
    """Only the last proven write binds; an earlier match does not survive a rewrite."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    other = {**kept, "summary": "rewritten afterwards"}
    writes = [kept, other] if rewritten_last else [other, kept]
    steps = [_legacy_analysis_write(write)["steps"][0] for write in writes]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps({"steps": steps}))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert (len(inventory.issues) == 0) is proven


@pytest.mark.parametrize(
    "outcome",
    [None, "The command exited with code 1.", "Command rejected by the user."],
)
def test_heredoc_that_did_not_run_to_a_zero_exit_is_quarantined(
    tmp_path: Path, outcome: str | None
) -> None:
    """A heredoc without a zero-exit observation is quarantined."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(
            _legacy_heredoc_analysis_write(
                _HEREDOC_FORMS["redirect_after"],
                {key: value for key, value in report.items() if key != "trial_name"},
                outcome=outcome,
            )
        )
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


@pytest.mark.parametrize("later", ["not json at all", '{"summary": 1, "checks": []}'])
def test_a_later_unusable_write_replaces_an_earlier_proven_report(
    tmp_path: Path, later: str
) -> None:
    """A later malformed or invalid write replaces the earlier proven report."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    steps = [
        _legacy_analysis_write(kept)["steps"][0],
        {
            "source": "agent",
            "tool_calls": [
                {
                    "function_name": "write_to_file",
                    "arguments": {
                        "TargetFile": "/app/analysis.json",
                        "CodeContent": later,
                    },
                }
            ],
        },
    ]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps({"steps": steps}))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


_LATER_COMMANDS = {
    "redirect": "printf '%s' '{{}}' > /app/analysis.json # {body}",
    "failing_redirect": "printf '{{}}' > /app/analysis.json; false # {body}",
    "truncate": "truncate -s 0 /app/analysis.json # {body}",
    "rm": "rm /app/analysis.json # {body}",
    "install": "install /tmp/new /app/analysis.json # {body}",
    "cp_destination": "cp /tmp/new /app/analysis.json # {body}",
    "cp_redirected": "cp /tmp/new /app/analysis.json 2>&1 # {body}",
    "sed_flags": "sed -E -i 's/a/b/' /app/analysis.json # {body}",
    "sed_long": "sed --in-place 's/a/b/' /app/analysis.json # {body}",
    "perl": "perl -pi -e 's/a/b/' /app/analysis.json # {body}",
    "clobber": "echo x >| /app/analysis.json # {body}",
    "compound": "cd /app && echo x > analysis.json # {body}",
    "python_variable_path": (
        "python3 - <<'PY'\np = '/app/analysis.json'\nopen(p, 'w').write('x')\n"
        "PY # {body}"
    ),
    "cp_into_directory": "cp /tmp/analysis.json /app/ # {body}",
    "sponge": "jq . /tmp/x | sponge /app/analysis.json # {body}",
    "python_script": "python3 fix.py /app/analysis.json # {body}",
    "pathlib_open": (
        "python3 -c \"from pathlib import Path; Path('/app/analysis.json').open('w')\""
        " # {body}"
    ),
    "python_shutil": (
        "python3 -c \"import shutil; shutil.copy('/tmp/x', '/app/analysis.json')\""
        " # {body}"
    ),
}


@pytest.mark.parametrize("command", sorted(_LATER_COMMANDS))
def test_a_later_unseen_rewrite_of_the_analysis_file_drops_the_proof(
    tmp_path: Path, command: str
) -> None:
    """Any command that may have changed the file, however it exits, drops the proof."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    steps = [
        _legacy_analysis_write(kept)["steps"][0],
        _legacy_heredoc_analysis_write(
            _LATER_COMMANDS[command], kept, outcome="The command exited with code 1."
        )["steps"][0],
    ]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps({"steps": steps}))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


def test_copying_the_analysis_file_elsewhere_keeps_the_proof(tmp_path: Path) -> None:
    """A cp that only reads the file as its source leaves the proven report standing."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    steps = [
        _legacy_analysis_write(kept)["steps"][0],
        _legacy_heredoc_analysis_write(
            "cp /app/analysis.json /tmp/backup.json # {body}", kept
        )["steps"][0],
    ]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps({"steps": steps}))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert not inventory.issues


def test_view_file_readback_with_a_lone_surrogate_is_quarantined(
    tmp_path: Path,
) -> None:
    """A read-back that cannot be encoded to bytes is quarantined, never raised."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    trajectory = _legacy_view_file_read(kept)
    result = trajectory["steps"][0]["observation"]["results"][0]
    result["content"] = result["content"].replace("1: {", "1: {\ud800", 1)
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(trajectory, ensure_ascii=True)
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


def test_inventory_links_claude_legacy_write_to_exact_analyzer_trajectory(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(
            _legacy_claude_analysis_write(
                {key: value for key, value in report.items() if key != "trial_name"}
            )
        )
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert inventory.issues == ()


def test_legacy_aggregate_without_exact_trajectory_evidence_is_quarantined(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps({"steps": [{"content": json.dumps({"summary": "different"})}]})
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"
    assert issue.detail == (
        "legacy analyzer trajectory does not prove the aggregate result"
    )


def test_legacy_analyzer_trajectory_symlinked_parent_is_not_read(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    (candidate_dir / "artifacts/analysis.json").unlink()
    outside = tmp_path / "outside-trajectory.json"
    outside.write_text(
        json.dumps(
            {
                "content": json.dumps(
                    {key: value for key, value in report.items() if key != "trial_name"}
                )
            }
        )
    )
    (candidate_dir / "agent").symlink_to(outside.parent, target_is_directory=True)

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analysis job contains a symlinked evidence path"


def test_legacy_aggregate_ignores_report_shaped_user_input(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(
            {
                "steps": [
                    {
                        "source": "user",
                        "message": json.dumps(
                            {
                                key: value
                                for key, value in report.items()
                                if key != "trial_name"
                            }
                        ),
                    }
                ]
            }
        )
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"
    assert (
        issue.detail == "legacy analyzer trajectory does not prove the aggregate result"
    )


def test_malformed_present_analysis_sidecar_is_not_treated_as_legacy(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    artifact = jobs_root / "example/analyze/run-1/analysis-0/artifacts/analysis.json"
    artifact.write_text("not json")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "JSON artifact is unreadable"


def test_malformed_legacy_outcome_is_quarantined_without_aborting_inventory(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    (candidate_dir / "artifacts/analysis.json").unlink()
    malformed = {
        "summary": "malformed",
        "checks": {"reward_hacking": {"outcome": [], "explanation": "bad"}},
    }
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(
        json.dumps(_legacy_analysis_write(malformed))
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


def test_ambiguous_legacy_analyzer_trajectories_remain_quarantined(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate = json.loads((analysis_dir / "analysis.json").read_text())
    report = aggregate["results"][0]
    core_report = {key: value for key, value in report.items() if key != "trial_name"}
    for trial_name in ("analysis-0", "analysis-duplicate"):
        if trial_name == "analysis-duplicate":
            _write_trial(
                analysis_dir,
                trial_id=uuid4(),
                trial_name=trial_name,
                task_name="analyze-task-a__trial",
                marker="d",
            )
        else:
            (analysis_dir / trial_name / "artifacts/analysis.json").unlink()
        trajectory = analysis_dir / trial_name / "agent/trajectory.json"
        trajectory.parent.mkdir(exist_ok=True)
        trajectory.write_text(json.dumps(_legacy_analysis_write(core_report)))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    [issue] = inventory.issues
    assert issue.code == "analysis_ambiguous"
    assert issue.detail == "analysis attempts lack an unambiguous completion order"


def test_inventory_matches_retained_analysis_to_any_attempt(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    failed_report = {
        "trial_name": "task-a__trial",
        "summary": "failed first attempt",
        "checks": {
            "reward_hacking": {
                "outcome": "fail",
                "explanation": "first attempt was inconclusive",
            }
        },
    }
    aggregate["results"].insert(0, failed_report)
    aggregate_path.write_text(json.dumps(aggregate))

    failed_trial_name = "analysis-retry-first"
    _write_trial(
        analysis_dir,
        trial_id=uuid4(),
        trial_name=failed_trial_name,
        task_name="analyze-task-a__trial",
        marker="d",
    )
    failed_artifact = analysis_dir / failed_trial_name / "artifacts/analysis.json"
    failed_artifact.parent.mkdir(parents=True)
    failed_artifact.write_text(
        json.dumps(
            {key: value for key, value in failed_report.items() if key != "trial_name"}
        )
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    retained = next(
        trial for trial in dataset.trials if trial.trial_name == "task-a__trial"
    )
    assert retained.analysis.report["summary"] == "analysis a"
    assert retained.analysis.source_trial_dir.name == "analysis-0"
    assert inventory.issues == ()


def test_retained_sidecar_orders_naive_timestamps_for_identical_candidates(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    report = aggregate["results"][0]
    _set_analysis_finished_at(analysis_dir, "analysis-0", "2026-09-06T01:14:26")
    _write_analysis_candidate(
        analysis_dir,
        trial_name="analysis-newer",
        target_trial_name="task-a__trial",
        report=report,
        marker="d",
        finished_at="2026-09-06T01:14:52",
    )
    aggregate["results"].append(report)
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    retained = next(
        trial for trial in dataset.trials if trial.trial_name == "task-a__trial"
    )
    assert retained.analysis.source_trial_dir.name == "analysis-newer"
    assert inventory.issues == ()


def test_missing_sidecar_orders_naive_timestamps_for_identical_candidates(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    source_dir = jobs_root / "example/source/run-1"
    (source_dir / "task-a__trial/analysis.json").unlink()
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    report = aggregate["results"][0]
    _set_analysis_finished_at(analysis_dir, "analysis-0", "2026-09-06T01:14:26")
    _write_analysis_candidate(
        analysis_dir,
        trial_name="analysis-newer",
        target_trial_name="task-a__trial",
        report=report,
        marker="d",
        finished_at="2026-09-06T01:14:52",
    )
    aggregate["results"].append(report)
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    retained = next(
        trial for trial in dataset.trials if trial.trial_name == "task-a__trial"
    )
    assert retained.analysis.source_trial_dir.name == "analysis-newer"
    assert inventory.issues == ()


def test_mixed_naive_and_aware_candidate_timestamps_are_ambiguous(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    report = aggregate["results"][0]
    _set_analysis_finished_at(analysis_dir, "analysis-0", "2026-09-06T01:14:26")
    _write_analysis_candidate(
        analysis_dir,
        trial_name="analysis-aware",
        target_trial_name="task-a__trial",
        report=report,
        marker="d",
        finished_at="2026-09-06T01:14:52Z",
    )
    aggregate["results"].append(report)
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    [issue] = inventory.issues
    assert issue.code == "analysis_ambiguous"


def test_identical_core_candidates_are_scoped_to_their_source_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    source_dir = jobs_root / "example/source/run-1"
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    shared_core = {
        "summary": "shared analysis",
        "checks": {
            "reward_hacking": {
                "outcome": "pass",
                "explanation": "same result for different source trials",
            }
        },
    }
    for ordinal, marker in enumerate(("a", "b")):
        source_trial_name = f"task-{marker}__trial"
        report = {"trial_name": source_trial_name, **shared_core}
        aggregate["results"][ordinal] = report
        (source_dir / source_trial_name / "analysis.json").write_text(
            json.dumps(report)
        )
        artifact = analysis_dir / f"analysis-{ordinal}/artifacts/analysis.json"
        artifact.write_text(json.dumps(shared_core))
        _set_analysis_finished_at(
            analysis_dir,
            f"analysis-{ordinal}",
            f"2026-09-06T01:14:{26 + ordinal:02d}Z",
        )
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    selected = {
        trial.trial_name: trial.analysis
        for trial in dataset.trials
        if trial.trial_name in {"task-a__trial", "task-b__trial"}
    }
    assert selected["task-a__trial"].source_trial_dir.name == "analysis-0"
    assert selected["task-b__trial"].source_trial_dir.name == "analysis-1"
    assert (
        len({analysis.source_analysis_trial_id for analysis in selected.values()}) == 2
    )
    assert len({analysis.trial_ref for analysis in selected.values()}) == 2
    assert len({analysis.trial_digest for analysis in selected.values()}) == 2
    assert inventory.issues == ()


def test_retained_sidecar_excludes_newer_errored_identical_candidate(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    report = aggregate["results"][0]
    _set_analysis_finished_at(analysis_dir, "analysis-0", "2026-09-06T01:14:26Z")
    _write_analysis_candidate(
        analysis_dir,
        trial_name="analysis-newer-errored",
        target_trial_name="task-a__trial",
        report=report,
        marker="d",
        finished_at="2026-09-06T01:14:52Z",
        exception_info={"exception_type": "RuntimeError"},
    )
    aggregate["results"].append(report)
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    retained = next(
        trial for trial in dataset.trials if trial.trial_name == "task-a__trial"
    )
    assert retained.analysis.source_trial_dir.name == "analysis-0"
    assert inventory.issues == ()


def test_identical_candidates_with_tied_completion_are_ambiguous(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    report = aggregate["results"][0]
    finished_at = "2026-09-06T01:14:26Z"
    _set_analysis_finished_at(analysis_dir, "analysis-0", finished_at)
    _write_analysis_candidate(
        analysis_dir,
        trial_name="analysis-tied",
        target_trial_name="task-a__trial",
        report=report,
        marker="d",
        finished_at=finished_at,
    )
    aggregate["results"].append(report)
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    [issue] = inventory.issues
    assert issue.code == "analysis_ambiguous"


def test_missing_sidecar_selects_newest_non_errored_attempt(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    source_dir = jobs_root / "example/source/run-1"
    (source_dir / "task-a__trial/analysis.json").unlink()
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    aggregate["results"][0] = _write_analysis_attempt(
        analysis_dir,
        trial_name="analysis-older",
        target_trial_name="task-a__trial",
        summary="older analysis",
        marker="d",
        finished_at="2026-09-06T01:14:26Z",
    )
    aggregate["results"].append(
        _write_analysis_attempt(
            analysis_dir,
            trial_name="analysis-newer",
            target_trial_name="task-a__trial",
            summary="newer analysis",
            marker="e",
            finished_at="2026-09-06T01:14:52Z",
        )
    )
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    retained = next(
        trial for trial in dataset.trials if trial.trial_name == "task-a__trial"
    )
    assert retained.analysis.report["summary"] == "newer analysis"
    assert retained.analysis.source_trial_dir.name == "analysis-newer"
    assert inventory.issues == ()


def test_missing_sidecar_excludes_errored_attempt(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    source_dir = jobs_root / "example/source/run-1"
    (source_dir / "task-a__trial/analysis.json").unlink()
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    aggregate["results"].insert(
        0,
        _write_analysis_attempt(
            analysis_dir,
            trial_name="analysis-errored",
            target_trial_name="task-a__trial",
            summary="errored analysis",
            marker="d",
            finished_at="2026-09-06T01:15:52Z",
            exception_info={"exception_type": "RuntimeError"},
        ),
    )
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    retained = next(
        trial for trial in dataset.trials if trial.trial_name == "task-a__trial"
    )
    assert retained.analysis.report["summary"] == "analysis a"
    assert retained.analysis.source_trial_dir.name == "analysis-0"
    assert inventory.issues == ()


def test_missing_sidecar_without_attempt_order_is_ambiguous(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    source_dir = jobs_root / "example/source/run-1"
    (source_dir / "task-a__trial/analysis.json").unlink()
    analysis_dir = jobs_root / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    aggregate["results"].insert(
        0,
        _write_analysis_attempt(
            analysis_dir,
            trial_name="analysis-undated",
            target_trial_name="task-a__trial",
            summary="undated analysis",
            marker="d",
            finished_at=None,
        ),
    )
    aggregate_path.write_text(json.dumps(aggregate))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    [issue] = inventory.issues
    assert issue.code == "analysis_ambiguous"


def test_legacy_schema_1_0_missing_receipt_remains_inventory_eligible(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert len(inventory.datasets) == 1
    assert inventory.issues == ()


def test_schema_1_1_missing_receipt_is_not_inventory_eligible(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    _update_catalog(catalog_root, schema_version="1.1")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "dataset_blocked"
    assert issue.detail == "admission_receipt:missing"


def test_digest_mismatched_receipt_is_not_inventory_eligible(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    (catalog_root / "example/admission.json").write_text("{}")
    _update_catalog(
        catalog_root,
        schema_version="1.1",
        admission={
            "path": "example/admission.json",
            "digest": "sha256:" + "0" * 64,
        },
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "dataset_blocked"
    assert "admission_receipt:digest_mismatch" in issue.detail.split(", ")


def test_large_legacy_dataset_is_inventory_eligible(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    _update_catalog(catalog_root, task_count=25_001)

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert len(inventory.datasets) == 1
    assert inventory.issues == ()


def test_dataset_root_slug_can_select_catalog_dataset(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    inventory = inventory_cli_runs(catalog_root, jobs_root, dataset_ids=("example",))

    assert [dataset.catalog_dataset_id for dataset in inventory.datasets] == [
        "example/benchmark"
    ]
    assert inventory.issues == ()


def test_inventory_preserves_the_exact_selected_publication_target(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    selected = uuid4()

    inventory = inventory_cli_runs(
        catalog_root,
        jobs_root,
        publication_targets=(DatasetPublicationTarget("example/benchmark", selected),),
    )

    assert [dataset.publication_dataset_id for dataset in inventory.datasets] == [
        selected,
    ]
    assert inventory.issues == ()


def test_publication_aliases_cannot_select_two_versions_of_one_catalog_entry(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    with pytest.raises(ValueError, match="multiple publication targets"):
        inventory_cli_runs(
            catalog_root,
            jobs_root,
            publication_targets=(
                DatasetPublicationTarget("example", uuid4()),
                DatasetPublicationTarget("example/benchmark", uuid4()),
            ),
        )


def test_publication_target_cannot_match_two_catalog_entries(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    path = catalog_root / "catalog.json"
    catalog = json.loads(path.read_text())
    duplicate = dict(catalog["datasets"][0])
    duplicate.update(
        {
            "manifest_path": "other/tasks/dataset.toml",
            "path": "other",
            "task_index": "other/task-index.json",
            "tasks_path": "other/tasks",
        }
    )
    catalog["datasets"].append(duplicate)
    path.write_text(json.dumps(catalog))

    with pytest.raises(ValueError, match="selects multiple catalog entries"):
        inventory_cli_runs(
            catalog_root,
            jobs_root,
            publication_targets=(
                DatasetPublicationTarget("example/benchmark", uuid4()),
            ),
        )


def test_blocked_catalog_entry_still_makes_publication_selector_ambiguous(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    path = catalog_root / "catalog.json"
    catalog = json.loads(path.read_text())
    blocked = dict(catalog["datasets"][0])
    blocked.update(
        {
            "id": "blocked/benchmark",
            "path": "example/benchmark",
            "readiness": "blocked",
            "manifest_path": "example/benchmark/tasks/dataset.toml",
            "task_index": "example/benchmark/task-index.json",
            "tasks_path": "example/benchmark/tasks",
        }
    )
    catalog["datasets"].append(blocked)
    path.write_text(json.dumps(catalog))

    with pytest.raises(ValueError, match="selects multiple catalog entries"):
        inventory_cli_runs(
            catalog_root,
            jobs_root,
            publication_targets=(
                DatasetPublicationTarget("example/benchmark", uuid4()),
            ),
        )


def test_run_selector_cannot_match_two_selected_catalog_entries(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    path = catalog_root / "catalog.json"
    catalog = json.loads(path.read_text())
    duplicate = dict(catalog["datasets"][0])
    duplicate.update(
        {
            "id": "other/benchmark",
            "path": "example/benchmark",
            "manifest_path": "example/benchmark/tasks/dataset.toml",
            "task_index": "example/benchmark/task-index.json",
            "tasks_path": "example/benchmark/tasks",
        }
    )
    catalog["datasets"].append(duplicate)
    path.write_text(json.dumps(catalog))

    with pytest.raises(ValueError, match="run selector selects multiple"):
        inventory_cli_runs(
            catalog_root,
            jobs_root,
            run_ids={"example/benchmark": "old-run"},
            publication_targets=(
                DatasetPublicationTarget("example", uuid4()),
                DatasetPublicationTarget("other/benchmark", uuid4()),
            ),
        )


def test_publication_target_must_match_one_catalog_entry(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    with pytest.raises(ValueError, match="selects no catalog entry"):
        inventory_cli_runs(
            catalog_root,
            jobs_root,
            publication_targets=(DatasetPublicationTarget("missing", uuid4()),),
        )


def test_publication_target_rejects_an_unmatched_run_selector(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    with pytest.raises(ValueError, match="run selector does not match"):
        inventory_cli_runs(
            catalog_root,
            jobs_root,
            run_ids={"another-dataset": "accepted-run"},
            publication_targets=(
                DatasetPublicationTarget("example/benchmark", uuid4()),
            ),
        )


def test_run_selector_aliases_cannot_select_two_runs_of_one_catalog_entry(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    with pytest.raises(ValueError, match="multiple run selectors"):
        inventory_cli_runs(
            catalog_root,
            jobs_root,
            run_ids={
                "example": "accepted-run",
                "example/benchmark": "another-run",
            },
            publication_targets=(
                DatasetPublicationTarget("example/benchmark", uuid4()),
            ),
        )


def test_two_exact_runs_require_explicit_run_selection(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, source_ref = _accepted_evidence(tmp_path)
    path = catalog_root / "example/verification.json"
    verification = json.loads(path.read_text())
    duplicate = dict(verification["runs"][0], run_id="another-run", job=source_ref)
    verification["runs"].append(duplicate)
    path.write_text(json.dumps(verification))

    ambiguous = inventory_cli_runs(catalog_root, jobs_root)
    selected = inventory_cli_runs(
        catalog_root,
        jobs_root,
        run_ids={"example/benchmark": "accepted-run"},
    )

    assert ambiguous.datasets == ()
    assert [issue.code for issue in ambiguous.issues] == ["run_selection_ambiguous"]
    assert len(selected.datasets) == 1


def test_explicit_analyze_jobs_list_is_accepted(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    path = catalog_root / "example/verification.json"
    verification = json.loads(path.read_text())
    run = verification["runs"][0]
    run["analyze_jobs"] = [run.pop("analyze_job")]
    path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert inventory.issues == ()


def test_explicit_trial_selection_skips_excluded_source_trials(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["trials"] = run["trials"][:2]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    analysis_path = jobs_root / "example/analyze/run-1/analysis.json"
    analysis = json.loads(analysis_path.read_text())
    analysis["results"] = analysis["results"][:2]
    analysis_path.write_text(json.dumps(analysis))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_selected_trial_missing_from_source_job_invalidates_run(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    verification["runs"][0]["selected_trials"] = ["missing__trial"]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected trial is absent from the source job"


def test_selected_and_excluded_trials_must_be_disjoint(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial"]
    run["excluded_trials"] = ["task-a__trial"]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected_trials and excluded_trials must be disjoint"


def test_excluded_trials_requires_selected_trials(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    verification["runs"][0]["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "excluded_trials requires selected_trials"


def test_explicit_null_selected_trials_invalidates_run(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    verification["runs"][0]["selected_trials"] = None
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected_trials must be a non-empty list of unique names"


def test_stale_excluded_trial_name_invalidates_run(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["misspelled__trial"]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "excluded trial is absent from the source job"


def test_trial_selection_must_cover_every_source_directory(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial"]
    run["excluded_trials"] = ["task-b__trial"]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert (
        issue.detail == "selected_trials and excluded_trials must cover the source job"
    )


def test_unreadable_excluded_trial_does_not_block_selected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["trials"] = run["trials"][:2]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    analysis_path = jobs_root / "example/analyze/run-1/analysis.json"
    analysis = json.loads(analysis_path.read_text())
    analysis["results"] = analysis["results"][:2]
    analysis_path.write_text(json.dumps(analysis))
    (jobs_root / "example/source/run-1/task-c__trial/result.json").write_text(
        "{not json"
    )

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_excluded_trial_without_result_does_not_block_selected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["trials"] = run["trials"][:2]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))
    (jobs_root / "example/source/run-1/task-c__trial/result.json").unlink()

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_candidate_binding_uses_the_sanitized_result_path(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    source = jobs_root / "example/source/run-1"
    selected_path = source / "task-a__trial/result.json"
    selected = json.loads(selected_path.read_text())
    nested: object = "too deep"
    for _ in range(130):
        nested = {"child": nested}
    selected["structurally_excessive"] = nested
    selected_path.write_text(json.dumps(selected))

    forged_path = source / "task-c__trial/result.json"
    forged = json.loads(forged_path.read_text())
    forged["trial_name"] = "task-a__trial"
    forged_path.write_text(json.dumps(forged))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected trial is absent or unreadable"


def test_parseable_malformed_excluded_trial_does_not_block_selected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["trials"] = run["trials"][:2]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    excluded_path = jobs_root / "example/source/run-1/task-c__trial/result.json"
    excluded = json.loads(excluded_path.read_text())
    excluded["trial_name"] = "stale-excluded-name"
    excluded_path.write_text(json.dumps(excluded))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_selection_coverage_ignores_job_auxiliary_directories(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))
    (jobs_root / "example/source/run-1/auxiliary").mkdir()

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 2
    assert inventory.issues == ()


def test_malformed_excluded_analysis_does_not_block_selected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))
    excluded = jobs_root / "example/analyze/run-1/analysis-2/artifacts/analysis.json"
    excluded.write_text("{not json")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_misbound_excluded_analyzer_result_does_not_block_selected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    excluded_path = jobs_root / "example/analyze/run-1/analysis-2/result.json"
    excluded = json.loads(excluded_path.read_text())
    excluded["trial_name"] = "stale-analyzer-name"
    excluded_path.write_text(json.dumps(excluded))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_symlink_in_excluded_analyzer_trial_does_not_block_selected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    excluded = jobs_root / "example/analyze/run-1/analysis-2"
    (excluded / "unused").symlink_to(tmp_path / "outside")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_symlinked_analyzer_trial_directory_cannot_hide_selected_evidence(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    selected = jobs_root / "example/analyze/run-1/analysis-0"
    moved = tmp_path / "selected-analyzer-attempt"
    selected.rename(moved)
    selected.symlink_to(moved, target_is_directory=True)

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analysis trial directory is symlinked"


def test_unreadable_analyzer_attempt_cannot_disappear_from_selected_evidence(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))
    result_path = jobs_root / "example/analyze/run-1/analysis-0/result.json"
    result = json.loads(result_path.read_text())
    nested: object = "too deep"
    for _ in range(130):
        nested = {"child": nested}
    result["structurally_excessive"] = nested
    result_path.write_text(json.dumps(result))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analysis trial result is unreadable"


def test_selected_analyzer_without_trial_name_cannot_disappear(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    analysis = jobs_root / "example/analyze/run-1"
    malformed = analysis / "malformed-selected-attempt"
    shutil.copytree(analysis / "analysis-0", malformed)
    result_path = malformed / "result.json"
    result = json.loads(result_path.read_text())
    result["id"] = str(uuid4())
    result.pop("trial_name")
    result_path.write_text(json.dumps(result))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected analysis trial has no trial name"


def test_excluded_analyzer_without_uuid_does_not_block_selected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["trials"] = run["trials"][:2]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))
    analysis_path = jobs_root / "example/analyze/run-1/analysis.json"
    analysis = json.loads(analysis_path.read_text())
    analysis["results"] = analysis["results"][:2]
    analysis_path.write_text(json.dumps(analysis))
    excluded_path = jobs_root / "example/analyze/run-1/analysis-2/result.json"
    excluded = json.loads(excluded_path.read_text())
    excluded["id"] = "not-a-uuid"
    excluded_path.write_text(json.dumps(excluded))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-a__trial",
        "task-b__trial",
    }
    assert inventory.issues == ()


def test_selected_analyzer_cannot_reuse_an_excluded_trial_identity(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    analysis = jobs_root / "example/analyze/run-1"
    excluded = json.loads((analysis / "analysis-2/result.json").read_text())
    selected_path = analysis / "analysis-0/result.json"
    selected = json.loads(selected_path.read_text())
    selected["id"] = excluded["id"]
    selected_path.write_text(json.dumps(selected))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analysis job contains duplicate trial identities"


def test_selected_source_cannot_reuse_an_excluded_trial_identity(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    source = jobs_root / "example/source/run-1"
    excluded_path = source / "task-c__trial/result.json"
    excluded = json.loads(excluded_path.read_text())
    nested: object = "too deep"
    for _ in range(130):
        nested = {"child": nested}
    excluded["structurally_excessive"] = nested
    excluded_path.write_text(json.dumps(excluded))
    selected_path = source / "task-a__trial/result.json"
    selected = json.loads(selected_path.read_text())
    selected["id"] = excluded["id"]
    selected_path.write_text(json.dumps(selected))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "source job contains duplicate trial identities"


def test_selected_source_result_cannot_be_a_symlink(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    selected_path = jobs_root / "example/source/run-1/task-a__trial/result.json"
    selected_path.unlink()
    selected_path.symlink_to("../task-b__trial/result.json")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected trial result is symlinked"


def test_selected_source_trial_directory_cannot_be_a_symlink(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    source = jobs_root / "example/source/run-1"
    selected = source / "task-a__trial"
    backing = source / ".backing/task-a__trial"
    backing.parent.mkdir()
    selected.rename(backing)
    selected.symlink_to(backing.relative_to(source), target_is_directory=True)

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected source trial directory is symlinked"


def test_selected_source_trial_cannot_contain_a_nested_symlink(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    selected = jobs_root / "example/source/run-1/task-a__trial"
    (selected / "nested-link").symlink_to(tmp_path / "outside")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected source trial contains a symlinked evidence path"


def test_unselected_analyzer_attempt_does_not_block_complete_evidence(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    abandoned = jobs_root / "example/analyze/run-1/abandoned-attempt"
    abandoned.mkdir()
    (abandoned / "lock.json").write_text("{}")
    (abandoned / "result.json").write_text("{")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert inventory.issues == ()


def test_misbound_redundant_analyzer_attempt_does_not_block_complete_evidence(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis = jobs_root / "example/analyze/run-1"
    abandoned = analysis / "abandoned-attempt"
    shutil.copytree(analysis / "analysis-0", abandoned)
    result_path = abandoned / "result.json"
    result = json.loads(result_path.read_text())
    result["id"] = str(uuid4())
    result["trial_name"] = "stale-analyzer-name"
    result_path.write_text(json.dumps(result))
    artifact_path = abandoned / "artifacts/analysis.json"
    artifact = json.loads(artifact_path.read_text())
    artifact["summary"] = "stale redundant result"
    artifact_path.write_text(json.dumps(artifact))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert inventory.issues == ()


def test_escaping_analyze_job_reports_its_own_ref(tmp_path: Path) -> None:
    """A run_evidence_invalid from an analyzer ref names that ref."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    escaped = "jobs/example/analyze/run-1/../../outside"
    run["analyze_job"] = escaped
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "artifact reference must be an exact relative path"
    assert issue.artifact_ref == escaped


def test_escaping_analyze_jobs_entry_reports_that_entry(tmp_path: Path) -> None:
    """Only the escaping entry of analyze_jobs is named, not the source job."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    escaped = "jobs/example/analyze/run-1/../../outside"
    run.pop("analyze_job")
    run["analyze_jobs"] = ["jobs/example/analyze/run-1", escaped]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "artifact reference must be an exact relative path"
    assert issue.artifact_ref == escaped


def test_symlinked_analyze_job_reports_its_own_ref(tmp_path: Path) -> None:
    """A symlink that leaves the jobs root is blamed on the analyzer ref."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    outside = tmp_path / "outside-analyze"
    (jobs_root / "example/analyze/run-1").rename(outside)
    (jobs_root / "example/analyze/run-1").symlink_to(outside, target_is_directory=True)

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "artifact reference escapes its configured root"
    assert issue.artifact_ref == "jobs/example/analyze/run-1"


def _link_analyze_job(jobs_root: Path, target: Path) -> str:
    """Move the accepted analyzer job to *target* and leave a link in its place."""
    analysis = jobs_root / "example/analyze/run-1"
    target.parent.mkdir(parents=True)
    analysis.rename(target)
    analysis.symlink_to(target, target_is_directory=True)
    return "jobs/example/analyze/run-1"


def test_analyze_job_linked_to_its_twin_path_is_accepted(tmp_path: Path) -> None:
    """A link to the same relative path under the twin root reads as that job."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    twin_root = tmp_path / "twin"
    twin_job = twin_root / "example/analyze/run-1"
    analysis_ref = _link_analyze_job(jobs_root, twin_job)

    inventory = inventory_cli_runs(catalog_root, jobs_root, jobs_twin_root=twin_root)

    assert inventory.issues == ()
    [dataset] = inventory.datasets
    assert len(dataset.trials) == 3
    assert {trial.analysis.job_ref for trial in dataset.trials} == {analysis_ref}
    assert {trial.analysis.source_job_dir for trial in dataset.trials} == {twin_job}


def test_source_job_linked_to_its_twin_path_is_accepted(tmp_path: Path) -> None:
    """The twin rule covers the source job, not only its analyzer."""
    catalog_root, jobs_root, _, source_ref = _accepted_evidence(tmp_path)
    twin_root = tmp_path / "twin"
    twin_job = twin_root / "example/source/run-1"
    twin_job.parent.mkdir(parents=True)
    source = jobs_root / "example/source/run-1"
    source.rename(twin_job)
    source.symlink_to(twin_job, target_is_directory=True)

    inventory = inventory_cli_runs(catalog_root, jobs_root, jobs_twin_root=twin_root)

    assert inventory.issues == ()
    [dataset] = inventory.datasets
    assert {trial.job_ref for trial in dataset.trials} == {source_ref}
    assert {trial.source_job_dir for trial in dataset.trials} == {twin_job}


def test_twin_link_is_refused_without_a_twin_root(tmp_path: Path) -> None:
    """The default keeps refusing a link that leaves the jobs root."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_ref = _link_analyze_job(jobs_root, tmp_path / "twin/example/analyze/run-1")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "artifact reference escapes its configured root"
    assert issue.artifact_ref == analysis_ref


@pytest.mark.parametrize(
    "target",
    [
        "twin/other/analyze/run-1",
        "twin/example/analyze/run-2",
        "twin/example/analyze/run-1/nested",
        "outside/example/analyze/run-1",
    ],
)
def test_link_off_the_exact_twin_path_is_refused(tmp_path: Path, target: str) -> None:
    """A twin root admits one path per reference, never the rest of its tree."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_ref = _link_analyze_job(jobs_root, tmp_path / target)

    inventory = inventory_cli_runs(
        catalog_root, jobs_root, jobs_twin_root=tmp_path / "twin"
    )

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "artifact reference escapes its configured root"
    assert issue.artifact_ref == analysis_ref


def test_twin_path_that_links_elsewhere_is_refused(tmp_path: Path) -> None:
    """A second link at the twin path cannot carry the reference further."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    twin_job = tmp_path / "twin/example/analyze/run-1"
    analysis_ref = _link_analyze_job(jobs_root, twin_job)
    elsewhere = tmp_path / "twin/scratch"
    twin_job.rename(elsewhere)
    twin_job.symlink_to(elsewhere, target_is_directory=True)

    inventory = inventory_cli_runs(
        catalog_root, jobs_root, jobs_twin_root=tmp_path / "twin"
    )

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.detail == "artifact reference escapes its configured root"
    assert issue.artifact_ref == analysis_ref


def test_link_inside_a_twin_analyze_job_is_refused(tmp_path: Path) -> None:
    """Reaching a job through its twin keeps the no-links-inside rule."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    twin_job = tmp_path / "twin/example/analyze/run-1"
    analysis_ref = _link_analyze_job(jobs_root, twin_job)
    report = twin_job / "analysis-0/artifacts/analysis.json"
    outside = tmp_path / "outside.json"
    report.rename(outside)
    report.symlink_to(outside)

    inventory = inventory_cli_runs(
        catalog_root, jobs_root, jobs_twin_root=tmp_path / "twin"
    )

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analysis job contains a symlinked evidence path"
    assert issue.artifact_ref == analysis_ref


async def test_twin_analyze_job_passes_the_protected_upload_checks(
    tmp_path: Path,
) -> None:
    """Protected upload refuses linked parents, so a twin must arrive resolved."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    twin_root = tmp_path / "twin"
    _link_analyze_job(jobs_root, twin_root / "example/analyze/run-1")
    [dataset] = inventory_cli_runs(
        catalog_root, jobs_root, jobs_twin_root=twin_root
    ).datasets
    analysis = dataset.trials[0].analysis
    trial_name = analysis.source_trial_dir.name
    checks = analysis.report["checks"]
    report = {"checks": {**checks, "task_specification": checks["reward_hacking"]}}
    storage = LocalFileStorage(tmp_path / "objects")

    stored = await store_cli_trial_artifacts(
        storage,
        tmp_path / "cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=analysis.source_job_dir,
        source_trial_dir=analysis.source_trial_dir,
        evidence_policy="numeric-grading-v1",
        evidence_role="analysis",
        agent_name=analysis.agent,
        analysis_report=report,
        source_analysis_report_path=analysis.source_report_path,
        expected_analysis_report_digest=analysis.report_digest,
        expected_trial_digest=analysis.trial_digest,
        expected_job_digest=analysis.job_digest,
    )

    manifest = decode_layer_manifest(await storage.get_bytes(stored.snapshot_digest))
    assert f"{trial_name}/analysis.json" in {entry.path for entry in manifest}


def test_missing_analyzer_ref_keeps_the_source_job_ref(tmp_path: Path) -> None:
    """A run with no analyzer reference stays anchored to its source job."""
    catalog_root, jobs_root, _, source_ref = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    verification["runs"][0].pop("analyze_job")
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "accepted run has no exact analyzer job reference"
    assert issue.artifact_ref == source_ref


def test_repeated_analyze_jobs_entry_names_the_repeated_entry(
    tmp_path: Path,
) -> None:
    """A repeated analyze_jobs entry is named, not the source job."""
    catalog_root, jobs_root, _, source_ref = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    repeated = "jobs/example/analyze/run-1"
    run.pop("analyze_job")
    run["analyze_jobs"] = [repeated, repeated]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analyzer job references must be unique"
    assert issue.artifact_ref == repeated
    assert issue.artifact_ref != source_ref


def test_non_string_analyze_jobs_entry_keeps_the_source_job_ref(
    tmp_path: Path,
) -> None:
    """A non-string analyze_jobs entry has no ref of its own to report."""
    catalog_root, jobs_root, _, source_ref = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run.pop("analyze_job")
    run["analyze_jobs"] = ["jobs/example/analyze/run-1", 5]
    verification_path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analyzer job references must be strings"
    assert issue.artifact_ref == source_ref


def test_unknown_analyzer_target_invalidates_selected_evidence(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    verification_path.write_text(json.dumps(verification))

    result_path = jobs_root / "example/analyze/run-1/analysis-2/result.json"
    result = json.loads(result_path.read_text())
    result["task_name"] = "analyze-task-x__trial"
    result_path.write_text(json.dumps(result))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analysis trial targets an unknown source trial"


def test_analyzer_identity_must_be_unique_across_analyzer_jobs(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["task-a__trial", "task-b__trial"]
    run["excluded_trials"] = ["task-c__trial"]
    run.pop("analyze_job")
    run["analyze_jobs"] = [
        "jobs/example/analyze/run-1",
        "jobs/example/analyze/run-2",
    ]
    verification_path.write_text(json.dumps(verification))

    first = jobs_root / "example/analyze/run-1"
    second = jobs_root / "example/analyze/run-2"
    shutil.copytree(first, second)
    shutil.rmtree(second / "analysis-0")
    shutil.rmtree(second / "analysis-1")
    second_job = json.loads((second / "result.json").read_text())
    second_job["id"] = str(uuid4())
    second_job["n_trials"] = 1
    (second / "result.json").write_text(json.dumps(second_job))
    aggregate = json.loads((second / "analysis.json").read_text())
    aggregate["results"] = aggregate["results"][2:]
    (second / "analysis.json").write_text(json.dumps(aggregate))
    selected = json.loads((first / "analysis-0/result.json").read_text())
    excluded_path = second / "analysis-2/result.json"
    excluded = json.loads(excluded_path.read_text())
    excluded["id"] = selected["id"]
    excluded_path.write_text(json.dumps(excluded))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "analysis job contains duplicate trial identities"


def test_invalid_selected_path_is_rejected_before_result_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = ["../../other-job/trial"]
    run["excluded_trials"] = [
        "task-a__trial",
        "task-b__trial",
        "task-c__trial",
    ]
    verification_path.write_text(json.dumps(verification))

    def unexpected_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("invalid selection reached the shared result reader")

    monkeypatch.setattr(cli_run_artifacts, "_read_trial_results", unexpected_read)

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "selected trial is absent from the source job"


def test_trial_payload_name_must_match_its_source_directory(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    verification_path = catalog_root / "example/verification.json"
    verification = json.loads(verification_path.read_text())
    run = verification["runs"][0]
    run["selected_trials"] = [
        "task-a__trial",
        "task-b__trial",
        "task-c__trial",
    ]
    run["excluded_trials"] = []
    verification_path.write_text(json.dumps(verification))

    source = jobs_root / "example/source/run-1"
    forged_path = source / "task-c__trial/result.json"
    forged = json.loads(forged_path.read_text())
    forged["trial_name"] = "task-a__trial"
    forged_path.write_text(json.dumps(forged))
    (source / "task-a__trial/result.json").write_text("{not json")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    [issue] = inventory.issues
    assert issue.code == "run_evidence_invalid"
    assert issue.detail == "trial result is not bound to its source directory"


@pytest.mark.parametrize(
    "job_ref",
    ["newest under jobs/example/source", "../outside", "/tmp/outside"],
)
def test_non_exact_or_escaping_job_references_are_refused(
    tmp_path: Path, job_ref: str
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    path = catalog_root / "example/verification.json"
    verification = json.loads(path.read_text())
    verification["runs"][0]["job"] = job_ref
    path.write_text(json.dumps(verification))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    assert [issue.code for issue in inventory.issues] == ["run_evidence_invalid"]


def test_analysis_naming_another_source_trial_is_quarantined(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    sidecar = jobs_root / "example/source/run-1/task-a__trial/analysis.json"
    report = json.loads(sidecar.read_text())
    report["trial_name"] = "task-b__trial"
    sidecar.write_text(json.dumps(report))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert len(dataset.trials) == 2
    assert {trial.trial_name for trial in dataset.trials} == {
        "task-b__trial",
        "task-c__trial",
    }
    assert [issue.code for issue in inventory.issues] == ["analysis_target_mismatch"]


@pytest.mark.parametrize("readiness", ["blocked", "generated"])
def test_nonpublishable_catalog_entry_is_not_eligible(
    tmp_path: Path, readiness: str
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    catalog = json.loads((catalog_root / "catalog.json").read_text())
    catalog["datasets"][0]["readiness"] = readiness
    (catalog_root / "catalog.json").write_text(json.dumps(catalog))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert inventory.datasets == ()
    assert [issue.code for issue in inventory.issues] == ["dataset_blocked"]


def test_unreadable_source_trial_never_becomes_a_candidate(tmp_path: Path) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    bad = jobs_root / "example/source/run-1/task-b__trial/result.json"
    bad.write_text("{not json")

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert [trial.trial_name for trial in dataset.trials] == [
        "task-a__trial",
        "task-c__trial",
    ]
    assert [issue.code for issue in inventory.issues] == ["source_trial_unreadable"]


def test_misbound_source_trial_does_not_hide_valid_unselected_trials(
    tmp_path: Path,
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    bad = jobs_root / "example/source/run-1/task-b__trial/result.json"
    payload = json.loads(bad.read_text())
    payload["trial_name"] = "stale-trial-name"
    bad.write_text(json.dumps(payload))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [dataset] = inventory.datasets
    assert [trial.trial_name for trial in dataset.trials] == [
        "task-a__trial",
        "task-c__trial",
    ]
    [issue] = inventory.issues
    assert issue.code == "source_trial_incomplete"
    assert (
        issue.detail == "1 source trial result(s) were not bound to their directories"
    )


def test_inventory_executes_no_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError((args, kwargs))

    monkeypatch.setattr(subprocess, "run", forbidden)

    assert len(inventory_cli_runs(catalog_root, jobs_root).datasets) == 1


def _publication_evidence(tmp_path: Path):
    catalog, jobs, ids, ref = _accepted_evidence(tmp_path)

    def required_checks(value):
        if isinstance(value, dict):
            if "checks" in value:
                value["checks"]["task_specification"] = {
                    "outcome": "pass",
                    "explanation": "valid task",
                }
            for child in value.values():
                required_checks(child)
        elif isinstance(value, list):
            for child in value:
                required_checks(child)

    for result_path in jobs.glob("**/*.json"):
        result = json.loads(result_path.read_text())
        required_checks(result)
        if "trial_name" in result:
            result["finished_at"] = "2026-09-15T12:00:00Z"
        result_path.write_text(json.dumps(result))
    return catalog, jobs, ids, ref.removeprefix("jobs/")


def _publication_inventory(catalog: Path, jobs: Path):
    return inventory_cli_runs(
        catalog,
        jobs,
        publication_targets=(
            DatasetPublicationTarget(
                "example/benchmark", UUID("11111111-1111-4111-8111-111111111111")
            ),
        ),
        run_ids={"example/benchmark": "accepted-run"},
        existing_publication_evidence=True,
    )


def test_publication_evidence_uses_frozen_evidence_without_source_admission(
    tmp_path, monkeypatch
):
    catalog, jobs, ids, _ = _publication_evidence(tmp_path)
    path = catalog / "catalog.json"
    document = json.loads(path.read_text())
    document["datasets"][0]["readiness"] = "generated"
    path.write_text(json.dumps(document))
    before = path.read_bytes()
    assert (
        inventory_cli_runs(
            catalog,
            jobs,
            publication_targets=(
                DatasetPublicationTarget("example/benchmark", uuid4()),
            ),
        )
        .issues[0]
        .code
        == "dataset_blocked"
    )

    def refuse(*args):
        raise AssertionError("full mutable-source admission must not run")

    monkeypatch.setattr(cli_run_artifacts, "load_catalog_snapshot", refuse)
    inventory = _publication_inventory(catalog, jobs)
    assert not inventory.issues
    assert [trial.source_trial_id for trial in inventory.datasets[0].trials] == ids
    assert inventory.datasets[0].publication_dataset_id == UUID(
        "11111111-1111-4111-8111-111111111111"
    )
    assert all(
        trial.trial_digest.startswith("sha256:")
        and trial.analysis.report_digest.startswith("sha256:")
        for trial in inventory.datasets[0].trials
    )
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"dataset_ids": ("example",)},
        {
            "publication_targets": (
                DatasetPublicationTarget("example/benchmark", uuid4()),
            )
        },
    ],
)
def test_publication_evidence_requires_explicit_publication_and_run(tmp_path, kwargs):
    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    with pytest.raises(ValueError):
        inventory_cli_runs(catalog, jobs, existing_publication_evidence=True, **kwargs)


@pytest.mark.parametrize(
    "mutation",
    [
        {"finished_at": None},
        {"finished_at": "bad"},
        {"exception_info": {"exception_type": "Failure"}},
        {"verifier_result": None},
        {"verifier_result": {"rewards": {}}},
        {"verifier_result": {"rewards": {"reward": True}}},
        {"verifier_result": {"rewards": {"reward": float("nan")}}},
        {"verifier_result": {"rewards": {"reward": float("inf")}}},
        {"verifier_result": {"rewards": {"reward": "1"}}},
    ],
)
def test_publication_evidence_rejects_incomplete_or_invalid_grade(tmp_path, mutation):
    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    path = jobs / ref / "task-a__trial/result.json"
    result = json.loads(path.read_text())
    result.update(mutation)
    path.write_text(json.dumps(result))
    inventory = _publication_inventory(catalog, jobs)
    assert any(
        issue.code == "publication_evidence_incomplete" for issue in inventory.issues
    )


def test_publication_evidence_still_requires_exact_analyzer(tmp_path):
    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    (jobs / ref / "task-a__trial/analysis.json").write_text("{}")
    assert _publication_inventory(catalog, jobs).issues


def test_publication_evidence_requires_analyzer_completion(tmp_path):
    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    for path in jobs.glob("**/analysis-0/result.json"):
        result = json.loads(path.read_text())
        result["finished_at"] = None
        path.write_text(json.dumps(result))
    assert _publication_inventory(catalog, jobs).issues


@pytest.mark.parametrize("authority", ["absent", "invalid"])
def test_publication_completed_grade_rejects_untrusted_evidence(tmp_path, authority):
    """Only a cancelled trial is refused; an attestation refusal no longer is."""
    from dataclasses import replace

    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    trial = _publication_inventory(catalog, jobs).datasets[0].trials[0]
    candidate = replace(
        trial.trial_candidate,
        evidence=replace(trial.trial_candidate.evidence, authority=authority),
    )
    if authority == "invalid":
        cli_run_artifacts._validate_completed_grade(candidate)
        return
    with pytest.raises(ValueError, match="evidence is unavailable"):
        cli_run_artifacts._validate_completed_grade(candidate)


@pytest.mark.parametrize("missing", ["reward_hacking", "task_specification", "both"])
def test_explicit_publication_inventory_requires_both_canonical_checks(
    tmp_path, missing
):
    catalog, jobs, _, _ = _publication_evidence(tmp_path)

    def remove(value):
        if isinstance(value, dict):
            if "checks" in value:
                if missing == "both":
                    value["checks"] = {"unrelated": {"outcome": "pass"}}
                else:
                    value["checks"].pop(missing, None)
            for child in value.values():
                remove(child)
        elif isinstance(value, list):
            for child in value:
                remove(child)

    for path in jobs.glob("**/*.json"):
        data = json.loads(path.read_text())
        remove(data)
        path.write_text(json.dumps(data))
    assert any(
        issue.code == "publication_evidence_incomplete"
        for issue in _publication_inventory(catalog, jobs).issues
    )
    assert not inventory_cli_runs(catalog, jobs).issues


@pytest.mark.parametrize(
    "kind,dimension,accepted",
    [
        ("judge", "reward", False),
        ("unknown", "reward", False),
        ("aggregate", "missing", False),
        ("aggregate", "reward", True),
    ],
)
def test_completed_grade_retains_persisted_reward_error_semantics(
    tmp_path, kind, dimension, accepted
):
    from dataclasses import replace

    from ge_api.services.cli_run_artifacts import _validate_completed_grade

    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    trial = inventory_cli_runs(catalog, jobs).datasets[0].trials[0]
    candidate = replace(
        trial.trial_candidate,
        evidence=replace(
            trial.trial_candidate.evidence,
            reward_errors={
                dimension: {
                    "status": "errored",
                    "error": "fixture judge failure",
                    "kind": kind,
                    "attempts": 1,
                }
            },
        ),
    )
    if accepted:
        _validate_completed_grade(candidate)
    else:
        with pytest.raises(ValueError, match="errored reward dimension"):
            _validate_completed_grade(candidate)


def test_legacy_analysis_report_path_pins_exact_raw_aggregate(tmp_path):
    from ge_core.layer_manifest import digest_bytes

    catalog, jobs, _, ref = _accepted_evidence(tmp_path)
    initial = inventory_cli_runs(catalog, jobs).datasets[0].trials[0]
    source_sidecar = initial.source_trial_dir / "analysis.json"
    source_sidecar.unlink()
    artifact = inventory_cli_runs(catalog, jobs).datasets[0].trials[0].analysis
    assert artifact.source_report_path == artifact.source_job_dir / "analysis.json"
    assert artifact.report_digest == digest_bytes(
        artifact.source_report_path.read_bytes()
    )


@pytest.mark.parametrize(
    "phase", ["zero_usage", "source_exception", "grader_incomplete"]
)
def test_completed_repair_rejects_ordinary_failed_attempt_classification(
    tmp_path, phase
):
    from dataclasses import replace

    from ge_api.services.cli_run_artifacts import _validate_completed_grade

    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    trial = inventory_cli_runs(catalog, jobs).datasets[0].trials[0]
    payload = dict(trial.trial_candidate.result)
    evidence = trial.trial_candidate.evidence
    if phase == "zero_usage":
        payload["agent_execution"] = {"finished_at": "2026-09-15T12:00:00Z"}
        payload["agent_result"] = {
            "n_input_tokens": 0,
            "n_cache_tokens": 0,
            "n_output_tokens": 0,
        }
    elif phase == "source_exception":
        evidence = replace(
            evidence,
            agent_record={"exception_info": {"exception_type": "GatewayError"}},
        )
    else:
        evidence = replace(evidence, reason="batch_grader_incomplete")
    with pytest.raises(ValueError, match="failed attempt"):
        _validate_completed_grade(
            replace(trial.trial_candidate, result=payload, evidence=evidence)
        )


@pytest.mark.parametrize("rewards", [{"score": 1}, {"mean_score": 1}])
def test_completed_repair_rejects_missing_primary_reward(tmp_path, rewards):
    from dataclasses import replace

    from ge_api.services.cli_run_artifacts import _validate_completed_grade

    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    candidate = inventory_cli_runs(catalog, jobs).datasets[0].trials[0].trial_candidate
    result = {**candidate.result, "verifier_result": {"rewards": rewards}}
    with pytest.raises(ValueError, match="primary reward"):
        _validate_completed_grade(replace(candidate, result=result))


@pytest.mark.parametrize(
    "steps, accepted",
    [
        ([{"source": "agent", "model_name": "google/gemini-flash"}], True),
        ([], False),
        ([{"source": "tool", "model_name": "google/gemini-flash"}], False),
        ([{"source": "agent", "model_name": " "}], False),
        ([{"source": "agent", "message": "called a model"}], False),
    ],
)
def test_explicit_publication_inventory_uses_typed_subscription_calls(
    tmp_path, steps, accepted
):
    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    trial = jobs / ref / "task-a__trial"
    path = trial / "result.json"
    result = json.loads(path.read_text())
    result["agent_result"] = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
    }
    result["agent_execution"] = {"finished_at": "2026-09-15T11:59:59Z"}
    path.write_text(json.dumps(result))
    agent = trial / "agent"
    agent.mkdir(exist_ok=True)
    (agent / "trajectory.json").write_text(json.dumps({"steps": steps}))
    original = path.read_bytes()
    inventory = _publication_inventory(catalog, jobs)
    failures = [
        issue
        for issue in inventory.issues
        if issue.code == "publication_evidence_incomplete"
    ]
    assert bool(failures) is not accepted
    candidate = inventory.datasets[0].trials[0].trial_candidate
    assert candidate.evidence.authority == "legacy_unverified"
    assert candidate.evidence.agent_model_calls_trusted is False
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "exception_type, accepted",
    [("AgentTimeoutError", True), ("VerifierTimeoutError", False)],
)
def test_typed_subscription_calls_preserve_graded_timeout_policy(
    tmp_path, exception_type, accepted
):
    """Only a graded agent time limit can complete interrupted publication evidence."""
    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    trial = jobs / ref / "task-a__trial"
    path = trial / "result.json"
    result = json.loads(path.read_text())
    result["exception_info"] = {"exception_type": exception_type}
    path.write_text(json.dumps(result))
    agent = trial / "agent"
    agent.mkdir(exist_ok=True)
    (agent / "trajectory.json").write_text(
        json.dumps(
            {"steps": [{"source": "agent", "model_name": "google/gemini-flash"}]}
        )
    )
    assert (
        any(
            issue.code == "publication_evidence_incomplete"
            for issue in _publication_inventory(catalog, jobs).issues
        )
        is not accepted
    )


def test_completed_grade_accepts_a_superseded_step_aggregate_error(tmp_path):
    """Protected publication validates the same step grades that ingestion persists."""
    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    candidate = (
        _publication_inventory(catalog, jobs).datasets[0].trials[0].trial_candidate
    )
    result = dict(candidate.result)
    result["exception_info"] = {"exception_type": "AgentTimeoutError"}
    result["step_results"] = [
        {
            "step_name": "judge",
            "verifier_result": {"rewards": {"quality": 0.25}},
        }
    ]
    evidence = replace(
        candidate.evidence,
        reward_errors={
            "judge/quality": {
                "status": "errored",
                "kind": "aggregate",
                "error": "superseded",
            }
        },
    )
    cli_run_artifacts._validate_completed_grade(
        replace(candidate, result=result, evidence=evidence)
    )


@pytest.mark.parametrize(
    ("error", "admitted"),
    [("AgentSafetyRefusalError", True), ("NonZeroAgentExitCodeError", False)],
)
def test_completed_grade_admits_an_agent_error_as_harbor_counts(
    tmp_path, error, admitted
):
    """As `_status` does: a graded refusal is admitted and a non-zero exit after model
    calls is refused, as Harbor's table counts their rewards (issue 1863)."""
    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    candidate = (
        _publication_inventory(catalog, jobs).datasets[0].trials[0].trial_candidate
    )
    result = dict(candidate.result)
    result["exception_info"] = {"exception_type": error}
    result["agent_execution"] = {
        "started_at": "2026-10-07T12:50:00Z",
        "finished_at": "2026-10-07T12:59:00Z",
    }
    evidence = replace(candidate.evidence, agent_model_calls=3)
    graded = replace(candidate, result=result, evidence=evidence)
    if admitted:
        cli_run_artifacts._validate_completed_grade(graded)
    else:
        with pytest.raises(ValueError, match="trial failed or has no result"):
            cli_run_artifacts._validate_completed_grade(graded)


def test_admin_typed_call_binding_rejects_same_byte_symlink(tmp_path):
    """Typed calls counted from a regular trajectory are refused at binding once a
    symlink to the same bytes replaces it; the inventory itself reads no symlink."""
    from ge_api.services.cli_run_import import (
        CliRunImportConflict,
        _validate_typed_call_source,
    )

    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    result_path = jobs / ref / "task-a__trial/result.json"
    payload = json.loads(result_path.read_text())
    payload["agent_result"] = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
    }
    payload["agent_execution"] = {"finished_at": "2026-09-15T11:59:59Z"}
    result_path.write_text(json.dumps(payload))
    agent = jobs / ref / "task-a__trial/agent"
    agent.mkdir(exist_ok=True)
    body = '{"steps":[{"source":"agent","model_name":"model"}]}'
    trajectory = agent / "trajectory.json"
    trajectory.write_text(body)
    artifact = _publication_inventory(catalog, jobs).datasets[0].trials[0]
    assert artifact.trial_candidate.evidence.agent_model_calls == 1
    target = tmp_path / "trajectory.json"
    target.write_text(body)
    trajectory.unlink()
    trajectory.symlink_to(target)
    with pytest.raises(CliRunImportConflict, match="typed model-call evidence changed"):
        _validate_typed_call_source(artifact)


@pytest.mark.parametrize("usage, accepted", [(0, False), (1, True), (None, True)])
def test_zero_typed_calls_cannot_authorize_zero_usage(tmp_path, usage, accepted):
    from ge_api.services.cli_run_import import _validate_typed_call_source

    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    trial = jobs / ref / "task-a__trial"
    path = trial / "result.json"
    payload = json.loads(path.read_text())
    payload["agent_result"] = (
        {}
        if usage is None
        else {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": usage,
        }
    )
    payload["agent_execution"] = {"finished_at": "2026-09-15T11:59:59Z"}
    path.write_text(json.dumps(payload))
    original_result = path.read_bytes()
    agent = trial / "agent"
    agent.mkdir(exist_ok=True)
    trajectory = agent / "trajectory.json"
    trajectory.write_text('{"steps":[]}')
    inventory = _publication_inventory(catalog, jobs)
    failures = [
        issue
        for issue in inventory.issues
        if issue.code == "publication_evidence_incomplete"
    ]
    assert bool(failures) is not accepted
    artifact = inventory.datasets[0].trials[0]
    assert artifact.trial_candidate.evidence.agent_model_calls == 0
    assert _validate_typed_call_source(artifact) is None
    # Removing non-admitting evidence cannot change the decision. Positive or
    # unknown usage is classified independently; zero usage still fails.
    trajectory.unlink()
    assert _validate_typed_call_source(artifact) is None
    if accepted:
        cli_run_artifacts._validate_completed_grade(artifact.trial_candidate)
    else:
        with pytest.raises(ValueError, match="failed attempt"):
            cli_run_artifacts._validate_completed_grade(artifact.trial_candidate)
    assert path.read_bytes() == original_result


@pytest.mark.parametrize("usage, binds", [(0, True), (1, False), (None, False)])
def test_optional_typed_calls_bind_only_when_rescuing_usage(tmp_path, usage, binds):
    from ge_api.services.cli_run_import import (
        CliRunImportConflict,
        _validate_typed_call_source,
    )

    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    trial = jobs / ref / "task-a__trial"
    path = trial / "result.json"
    payload = json.loads(path.read_text())
    payload["agent_result"] = (
        {}
        if usage is None
        else {"n_input_tokens": usage, "n_cache_tokens": 0, "n_output_tokens": usage}
    )
    payload["agent_execution"] = {"finished_at": "2026-09-15T11:59:59Z"}
    path.write_text(json.dumps(payload))
    original_result = path.read_bytes()
    trajectory = trial / "agent/trajectory.json"
    trajectory.parent.mkdir(exist_ok=True)
    trajectory.write_text('{"steps":[{"source":"agent","model_name":"model"}]}')
    inventory = _publication_inventory(catalog, jobs)
    assert not inventory.issues
    artifact = inventory.datasets[0].trials[0]
    trajectory.unlink()
    if binds:
        with pytest.raises(
            CliRunImportConflict, match="typed model-call evidence changed"
        ):
            _validate_typed_call_source(artifact)
    else:
        assert _validate_typed_call_source(artifact) is None
        cli_run_artifacts._validate_completed_grade(artifact.trial_candidate)
    assert path.read_bytes() == original_result


@pytest.mark.parametrize(
    "command",
    [
        # The shell ends the heredoc at the first `1` line; the rest is not written.
        "cat << '1' > /app/analysis.json\n{\"a\":\n1\n}\n1",
        # Only space, tab and newline may precede the command.
        "\u00a0cat << 'EOF' > /app/analysis.json\n{}\nEOF",
        "\x0bcat << 'EOF' > /app/analysis.json\n{}\nEOF",
    ],
)
def test_heredoc_content_refuses_what_a_shell_would_not_write_whole(
    command: str,
) -> None:
    """The heredoc parser refuses early delimiters and non-shell leading whitespace."""
    assert _heredoc_analysis_content(command) is None


def test_heredoc_content_is_the_exact_body() -> None:
    """The heredoc parser returns exactly the body the shell would write."""
    command = "cat > /app/analysis.json << 'EOF'\n{\"a\": 1}\nEOF\n"
    assert _heredoc_analysis_content(command) == '{"a": 1}'


def test_heredoc_body_is_never_rewritten_and_quotes_must_match() -> None:
    """A `<<` look-alike in the body stays as written; mismatched quotes fail."""
    body = '{"k": "see <<\\nfoo"}'
    command = f"cat <<'EOF' > /app/analysis.json\n{body}\nEOF"
    assert _heredoc_analysis_content(command) == body
    assert _heredoc_analysis_content(command.replace("<<'EOF'", "<<'EOF\"")) is None


@pytest.mark.parametrize(
    ("tool", "target_key"),
    [("Edit", "file_path"), ("replace_file_content", "TargetFile")],
)
def test_a_later_edit_tool_call_on_the_analysis_file_drops_the_proof(
    tmp_path: Path, tool: str, target_key: str
) -> None:
    """An edit-style tool aimed at the file drops the earlier proven report."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    edit = {
        "source": "agent",
        "tool_calls": [
            {
                "function_name": tool,
                "arguments": {target_key: "/app/analysis.json"},
            }
        ],
    }
    steps = [_legacy_analysis_write(kept)["steps"][0], edit]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps({"steps": steps}))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


def test_copying_out_with_a_target_directory_keeps_the_proof(tmp_path: Path) -> None:
    """`cp -t DIR file` reads the file as a source, so the proven report stands."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    steps = [
        _legacy_analysis_write(kept)["steps"][0],
        _legacy_heredoc_analysis_write("cp -t /tmp /app/analysis.json # {body}", kept)[
            "steps"
        ][0],
    ]
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps({"steps": steps}))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    assert not inventory.issues


def test_view_file_readback_with_an_oversized_line_count_is_quarantined(
    tmp_path: Path,
) -> None:
    """A thousand-digit Total Lines is quarantined for that trial, never raised."""
    catalog_root, jobs_root, _, _ = _accepted_evidence(tmp_path)
    analysis_dir = jobs_root / "example/analyze/run-1"
    candidate_dir = analysis_dir / "analysis-0"
    report = json.loads((analysis_dir / "analysis.json").read_text())["results"][0]
    kept = {key: value for key, value in report.items() if key != "trial_name"}
    trajectory = _legacy_view_file_read(kept)
    result = trajectory["steps"][0]["observation"]["results"][0]
    result["content"] = result["content"].replace(
        "Total Lines: ", "Total Lines: " + "9" * 5000 + "0", 1
    )
    (candidate_dir / "artifacts/analysis.json").unlink()
    (candidate_dir / "agent").mkdir()
    (candidate_dir / "agent/trajectory.json").write_text(json.dumps(trajectory))

    inventory = inventory_cli_runs(catalog_root, jobs_root)

    [issue] = inventory.issues
    assert issue.code == "analysis_invalid"


def test_publication_analysis_accepts_successfully_graded_agent_timeout(tmp_path):
    """The analysis aggregate may select an analyzer whose time limit still graded."""
    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    paths = list(jobs.glob("**/analysis-0/result.json"))
    assert paths
    for path in paths:
        result = json.loads(path.read_text())
        result["exception_info"] = {"exception_type": "AgentTimeoutError"}
        path.write_text(json.dumps(result))
    assert not _publication_inventory(catalog, jobs).issues


@pytest.mark.parametrize(
    ("error", "reward", "admitted"),
    [
        ("AgentSafetyRefusalError", True, True),
        ("AgentSafetyRefusalError", False, False),
        ("NonZeroAgentExitCodeError", True, False),
        ("NonZeroAgentExitCodeError", False, False),
    ],
)
def test_publication_analysis_admits_an_agent_error_as_harbor_counts(
    tmp_path, error, reward, admitted
):
    """Publication admits an agent error only where Harbor counts its reward: a graded
    refusal, never a non-zero exit, and no 0 for either without a reward."""
    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    paths = list(jobs.glob("**/analysis-0/result.json"))
    assert paths
    for path in paths:
        result = json.loads(path.read_text())
        result["exception_info"] = {"exception_type": error}
        # A Harbor result that ran its agent records the run's window and usage.
        result["agent_execution"] = {
            "started_at": "2026-10-08T13:20:00Z",
            "finished_at": "2026-10-08T13:29:50Z",
        }
        result["agent_result"] = dict.fromkeys(
            ("n_input_tokens", "n_cache_tokens", "n_output_tokens"), 1291
        )
        if not reward:
            result["verifier_result"] = None
            result["verifier"] = {
                "started_at": "2026-10-08T13:29:57Z",
                "finished_at": "2026-10-08T13:30:06Z",
            }
        path.write_text(json.dumps(result))
    assert bool(_publication_inventory(catalog, jobs).issues) is not admitted


def test_publication_analysis_accepts_an_agent_timeout_with_no_reward(tmp_path):
    """An analyzer that ran out of time before any reward is a finished 0."""
    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    paths = list(jobs.glob("**/analysis-0/result.json"))
    assert paths
    for path in paths:
        result = json.loads(path.read_text())
        result["exception_info"] = {"exception_type": "AgentTimeoutError"}
        result["verifier_result"] = None
        result["verifier"] = {
            "started_at": "2026-10-08T13:29:57Z",
            "finished_at": "2026-10-08T13:30:06Z",
        }
        path.write_text(json.dumps(result))
    assert not _publication_inventory(catalog, jobs).issues


@pytest.mark.parametrize("sidecar", [False, True])
@pytest.mark.parametrize("typed_calls", [False, True])
@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("timeout_location", ["root", "step"])
@pytest.mark.parametrize(
    "authority, reason",
    [
        ("legacy_unverified", None),
        ("absent", "trial_cancelled"),
        ("invalid", "artifact_hmac_mismatch"),
        ("invalid", "verifier_isolation_unproven"),
    ],
)
def test_analysis_selection_excludes_no_call_graded_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sidecar: bool,
    typed_calls: bool,
    protected: bool,
    timeout_location: str,
    authority: str,
    reason: str | None,
) -> None:
    """A newer timeout needs model calls and the selection path's grade authority."""
    from dataclasses import replace

    catalog, jobs, _, ref = _publication_evidence(tmp_path)
    if not sidecar:
        (jobs / ref / "task-a__trial/analysis.json").unlink()
    analysis_dir = jobs / "example/analyze/run-1"
    aggregate_path = analysis_dir / "analysis.json"
    aggregate = json.loads(aggregate_path.read_text())
    report = aggregate["results"][0]
    _write_analysis_candidate(
        analysis_dir,
        trial_name="analysis-newer-timeout",
        target_trial_name="task-a__trial",
        report=report,
        marker="d",
        finished_at="2026-09-15T12:01:00Z",
        exception_info={"exception_type": "AgentTimeoutError"},
    )
    result_path = analysis_dir / "analysis-newer-timeout/result.json"
    result = json.loads(result_path.read_text())
    result["agent_execution"] = {"finished_at": "2026-09-15T12:00:59Z"}
    result["agent_result"] = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
    }
    if timeout_location == "step":
        result["step_results"] = [
            {
                "exception_info": result.pop("exception_info"),
                "agent_result": result.pop("agent_result"),
                "agent_execution": result.pop("agent_execution"),
            }
        ]
    result_path.write_text(json.dumps(result))
    if typed_calls:
        trajectory = result_path.parent / "agent/trajectory.json"
        trajectory.parent.mkdir()
        trajectory.write_text(
            json.dumps({"steps": [{"source": "agent", "model_name": "model"}]})
        )
    aggregate["results"].append(report)
    aggregate_path.write_text(json.dumps(aggregate))
    read_trials = cli_run_artifacts._read_trial_results

    def with_timeout_authority(*args, **kwargs):
        """Supply platform-owned authority only for the newer timeout candidate."""
        batch = read_trials(*args, **kwargs)
        return replace(
            batch,
            candidates=[
                replace(
                    candidate,
                    evidence=replace(
                        candidate.evidence, authority=authority, reason=reason
                    ),
                )
                if candidate.result.get("trial_name") == "analysis-newer-timeout"
                else candidate
                for candidate in batch.candidates
            ],
        )

    monkeypatch.setattr(
        cli_run_artifacts, "_read_trial_results", with_timeout_authority
    )

    inventory = (
        _publication_inventory(catalog, jobs)
        if protected
        else inventory_cli_runs(catalog, jobs)
    )

    assert not inventory.issues
    retained = next(
        trial
        for trial in inventory.datasets[0].trials
        if trial.trial_name == "task-a__trial"
    )
    # An attestation refusal no longer keeps a graded timeout out (2026-10-19).
    selected_timeout = typed_calls and authority in {"legacy_unverified", "invalid"}
    assert retained.analysis.source_trial_dir.name == (
        "analysis-newer-timeout" if selected_timeout else "analysis-0"
    )


def test_ordinary_analysis_selection_preserves_existing_no_call_behavior(
    tmp_path: Path,
) -> None:
    """The timeout selection guard leaves ordinary analyzer selection unchanged."""
    from dataclasses import replace

    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    older = _publication_inventory(catalog, jobs).datasets[0].trials[0].analysis
    newer = replace(
        older.trial_candidate,
        result={
            **older.trial_candidate.result,
            "finished_at": "2026-09-15T12:01:00Z",
            "agent_execution": {"finished_at": "2026-09-15T12:00:59Z"},
            "agent_result": {
                "n_input_tokens": 0,
                "n_cache_tokens": 0,
                "n_output_tokens": 0,
            },
        },
    )
    assert cli_run_artifacts._newest_non_errored_candidate(
        (("older", "analysis-0", older.trial_candidate), ("newer", "analysis-1", newer))
    ) == ("newer", "analysis-1", newer)
    with pytest.raises(ValueError, match="failed attempt"):
        cli_run_artifacts._validate_completed_grade(newer)


def test_analysis_selection_skips_a_newer_attempt_whose_step_failed(
    tmp_path: Path,
) -> None:
    """A newer analyzer with a failed step is passed over for the older clean one."""
    from dataclasses import replace

    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    older = _publication_inventory(catalog, jobs).datasets[0].trials[0].analysis
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    newer = replace(
        older.trial_candidate,
        result={
            **older.trial_candidate.result,
            "finished_at": "2026-09-15T12:01:00Z",
            "step_results": [{"step_name": "review", "exception_info": crashed}],
        },
    )

    assert cli_run_artifacts._newest_non_errored_candidate(
        (("older", "analysis-0", older.trial_candidate), ("newer", "analysis-1", newer))
    ) == ("older", "analysis-0", older.trial_candidate)


def test_analysis_selection_reads_a_split_candidates_agent_record(
    tmp_path: Path,
) -> None:
    """A newer split-run analyzer whose failed step is only in its agent record is
    passed over for the older clean one."""
    from dataclasses import replace

    catalog, jobs, _, _ = _publication_evidence(tmp_path)
    older = _publication_inventory(catalog, jobs).datasets[0].trials[0].analysis
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    newer = replace(
        older.trial_candidate,
        result={**older.trial_candidate.result, "finished_at": "2026-09-15T12:01:00Z"},
        evidence=replace(
            older.trial_candidate.evidence,
            agent_record={
                "step_results": [{"step_name": "review", "exception_info": crashed}]
            },
        ),
    )

    assert cli_run_artifacts._newest_non_errored_candidate(
        (("older", "analysis-0", older.trial_candidate), ("newer", "analysis-1", newer))
    ) == ("older", "analysis-0", older.trial_candidate)
