"""Generated tasks use Harbor's separate grader and declared output transfer."""

import pytest
import toml
from harbor.models.task.config import VerifierEnvironmentMode
from harbor.models.task.verifier_mode import (
    resolve_effective_verifier_env_config,
    resolve_task_verifier_mode,
)
from test_upstream_lifecycle import _bundle, _result, _task

from ge_core.harbor.scaffold import HARBOR_SCHEMA_VERSION
from ge_core.plugins.skill2env._upstream.axes import sample_axes
from ge_core.plugins.skill2env._upstream.task_config import (
    build_authoritative_task_config,
    validate_harbor_task_toml,
    write_authoritative_task_toml,
)
from ge_core.plugins.skill2env._upstream.validation import TaskPostChecker


def test_authoritative_config_selects_independent_offline_grader(tmp_path):
    """Harbor resolves an independent bounded grader after a TOML round trip."""
    bundle = _bundle(tmp_path)
    result = _result(sample_axes(bundle, 0))
    config = build_authoritative_task_config(
        task_name="review", bundle=bundle, creator_result=result
    )
    config = validate_harbor_task_toml(config.model_dump_toml())
    assert config.schema_version == HARBOR_SCHEMA_VERSION
    assert resolve_task_verifier_mode(config) == VerifierEnvironmentMode.SEPARATE
    grader = resolve_effective_verifier_env_config(config, None)
    assert grader is not None
    assert grader is not config.environment
    assert grader.network_mode == "no-network"
    assert grader.allowed_hosts == []
    assert grader.cpus == 2
    assert grader.memory_mb == 4096
    assert grader.storage_mb == 4096
    assert grader.build_timeout_sec == 1200
    assert config.environment.network_mode == "no-network"
    assert config.artifacts == result.expected_artifacts


def test_host_writer_replaces_creator_shared_grader_config(tmp_path):
    """A creator-authored shared-mode request cannot select the grading boundary."""
    bundle = _bundle(tmp_path)
    result = _result(sample_axes(bundle, 0))
    (tmp_path / "task.toml").write_text('[verifier]\nenvironment_mode = "shared"\n')
    path = write_authoritative_task_toml(
        tmp_path, task_name="review", bundle=bundle, creator_result=result
    )
    assert resolve_task_verifier_mode(validate_harbor_task_toml(path.read_text())) == (
        VerifierEnvironmentMode.SEPARATE
    )


@pytest.mark.parametrize("damage", ["missing_recipe", "shared_mode"])
def test_postcheck_refuses_missing_or_shared_grader(tmp_path, damage):
    """Revalidation cannot accept a task without its private grading boundary."""
    bundle = _bundle(tmp_path)
    result = _result(sample_axes(bundle, 0))
    task = _task(tmp_path / "review", bundle, result)
    (task / "environment/Dockerfile").write_text("FROM python:3.12-slim-bookworm\n")
    grader = task / "tests/Dockerfile"
    grader.write_text("FROM python:3.12-slim-bookworm\nCOPY . /tests\n")
    if damage == "missing_recipe":
        grader.unlink()
    else:
        raw = toml.loads((task / "task.toml").read_text())
        raw["verifier"].pop("environment", None)
        raw["verifier"]["environment_mode"] = "shared"
        (task / "task.toml").write_text(toml.dumps(raw))
    report = TaskPostChecker().check(
        task, expected_name="review", bundle=bundle, creator_result=result
    )
    assert not report.ok
    assert any("Dockerfile" in error or "separate" in error for error in report.errors)


@pytest.mark.parametrize(
    "source",
    [
        "/",
        "/tests",
        "/tests/helper.py",
        "/logs",
        "/logs/verifier/reward.json",
        "/usr/bin",
        "/workspace/../tests",
        "relative",
    ],
)
def test_host_config_refuses_artifact_upload_outside_workspace(tmp_path, source):
    """Solver artifacts cannot replace private grader or image-owned paths."""
    from dataclasses import replace

    from ge_core.plugins.skill2env._upstream.task_config import HarborTaskConfigError

    bundle = _bundle(tmp_path)
    result = replace(_result(sample_axes(bundle, 0)), expected_artifacts=[source])
    with pytest.raises(HarborTaskConfigError, match="workspace"):
        build_authoritative_task_config(
            task_name="review", bundle=bundle, creator_result=result
        )


def test_archived_config_cannot_redirect_output_into_private_grader(tmp_path):
    """Archived task TOML retains the same transfer boundary as fresh generation."""
    from ge_core.plugins.skill2env._upstream.task_config import HarborTaskConfigError

    bundle = _bundle(tmp_path)
    result = _result(sample_axes(bundle, 0))
    config = build_authoritative_task_config(
        task_name="review", bundle=bundle, creator_result=result
    )
    raw = toml.loads(config.model_dump_toml())
    raw["artifacts"] = ["/tests"]
    with pytest.raises(HarborTaskConfigError, match="workspace"):
        validate_harbor_task_toml(toml.dumps(raw))


@pytest.mark.parametrize(
    "entrypoint, valid",
    [
        ('ENTRYPOINT ["/tests/test.sh"]\n', False),
        ("ENTRYPOINT /tests/test.sh\n", False),
        ('ENTRYPOINT ["sh", ' + chr(92) + '\n  "/tests/test.sh"]\n', False),
        ("ENTRYPOINT []\n", True),
        ("", True),
        ('RUN <<EOF\nprintf "ENTRYPOINT /tests/test.sh"\nEOF\n', True),
    ],
)
def test_private_grader_preserves_harbor_container_startup(tmp_path, entrypoint, valid):
    """Harbor can keep the grader alive before executing its private test script."""
    bundle = _bundle(tmp_path)
    result = _result(sample_axes(bundle, 0))
    task = _task(tmp_path / "task", bundle, result)
    recipe = task / "tests/Dockerfile"
    recipe.write_text(recipe.read_text() + entrypoint)
    report = TaskPostChecker().check(
        task, expected_name="review", bundle=bundle, creator_result=result
    )
    assert report.ok is valid, report.errors
    if not valid:
        assert any("ENTRYPOINT" in error for error in report.errors)
