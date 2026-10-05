"""Registry resolution of exact OCI bytes before source-build acceptance."""

import hashlib
import json
import subprocess

import pytest

from ge_core.plugins.skill2env._upstream import buildaudit


def test_pinned_oci_manifest_is_verified_from_registry_bytes(monkeypatch):
    """Resolve pinned OCI bytes despite Docker's manifest verification failure."""
    manifest = json.dumps(
        {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json"}
    )
    digest = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    reference = "python:3.12.7-slim-bookworm@" + digest
    calls = []

    def docker(args, *, timeout, env):
        """Reproduce the Docker failure and successful Buildx registry response."""
        calls.append(args)
        if args[:2] == ["manifest", "inspect"]:
            return subprocess.CompletedProcess(
                args, 1, "", "manifest verification failed"
            )
        payload = manifest if "--raw" in args else json.dumps({"config": {}})
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(buildaudit, "_docker", docker)
    auditor = buildaudit.BuildAuditor(registry_attempts=1)
    assert auditor._resolve_bases([reference]) == {reference: digest}
    assert calls == [
        ["buildx", "imagetools", "inspect", "--raw", reference],
        ["buildx", "imagetools", "inspect", "--format", "{{json .Image}}", reference],
    ]


def test_pinned_registry_content_mismatch_is_refused(monkeypatch):
    """A successful registry command cannot authorize bytes with a different digest."""
    manifest = (
        '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json"}'
    )
    monkeypatch.setattr(
        buildaudit,
        "_docker",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, manifest, ""),
    )
    with pytest.raises(
        buildaudit.BuildAuditError,
        match="registry manifest bytes differ from the immutable pin",
    ):
        buildaudit.BuildAuditor(registry_attempts=1)._resolve_bases(
            ["python:3.12.7-slim-bookworm@sha256:" + "a" * 64]
        )
