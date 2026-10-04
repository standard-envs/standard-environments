"""Immutable base configuration policy before downstream Harbor execution."""

import json
import subprocess

import pytest
from test_upstream_audit import INDEX_DIGEST, RAW_INDEX
from test_upstream_lifecycle import _bundle

from ge_core.plugins.skill2env._upstream import buildaudit, prompts
from ge_core.plugins.skill2env._upstream.axes import sample_axes


@pytest.mark.parametrize(
    "trigger",
    [
        "ADD https://example.com/input /workspace",
        "COPY --from=ghcr.io/example/input:tag / /workspace",
    ],
)
@pytest.mark.parametrize("multiarch", [False, True])
def test_inherited_triggers_refused_before_caching(monkeypatch, trigger, multiarch):
    """ONBUILD cannot acquire mutable sources outside the authored recipe policy."""
    calls = []
    image = {"architecture": "amd64", "os": "linux", "config": {"OnBuild": [trigger]}}
    configs = (
        {"linux/amd64": {"config": {}}, "linux/arm64": image} if multiarch else image
    )

    def docker(args, **kwargs):
        """Return exact manifest bytes and their corresponding image configs."""
        calls.append(args)
        payload = RAW_INDEX if "--raw" in args else json.dumps(configs)
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(buildaudit, "_docker", docker)
    auditor = buildaudit.BuildAuditor(registry_attempts=1)
    with pytest.raises(buildaudit.BuildAuditError, match="ONBUILD"):
        auditor._resolve_bases(["ghcr.io/example/base:v1"])
    assert auditor._base_image_cache == {}
    assert calls[-1][-1] == f"ghcr.io/example/base:v1@{INDEX_DIGEST}"


@pytest.mark.parametrize("payload", ["not JSON", "{}", '{"config":[]}'])
def test_unreadable_base_configuration_is_not_accepted(monkeypatch, payload):
    """Missing registry configuration evidence cannot become a trusted cache entry."""

    def docker(args, **kwargs):
        """Supply a valid manifest followed by unusable config metadata."""
        return subprocess.CompletedProcess(
            args, 0, RAW_INDEX if "--raw" in args else payload, ""
        )

    monkeypatch.setattr(buildaudit, "_docker", docker)
    auditor = buildaudit.BuildAuditor(registry_attempts=1)
    with pytest.raises(buildaudit.RegistryResolutionError):
        auditor._resolve_bases(["python:3.12-slim"])
    assert auditor._base_image_cache == {}


def test_creator_build_phase_requires_offline_dependency_install(tmp_path):
    """The phase overview cannot direct a creator to fetch dependencies in RUN."""
    bundle = _bundle(tmp_path)
    text = prompts.creator_prompt(
        bundle=bundle,
        task_name="task_sample",
        variant_index=0,
        axes=sample_axes(bundle, 0),
    )
    overview = text.split("Network policy has three distinct phases:", 1)[1].split(
        "## Inputs", 1
    )[0]
    assert "every RUN step is offline" in overview
    assert "vendored" in overview
    assert "may pull its base image and install pinned packages" not in overview
