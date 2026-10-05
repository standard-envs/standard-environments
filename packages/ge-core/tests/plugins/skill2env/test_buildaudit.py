"""Registry resolution of exact OCI bytes before source-build acceptance."""

import hashlib
import json
import subprocess

import pytest

from ge_core.plugins.skill2env._upstream import buildaudit


@pytest.mark.parametrize("count", [1, 16, 17])
@pytest.mark.parametrize("repeated", [False, True])
def test_registry_dependency_cap_precedes_any_lookup(monkeypatch, count, repeated):
    """Bound unique dependencies before registry work; repeated pins reuse the cache."""
    bases = [
        f"docker.io/library/alpine:variant-{0 if repeated else index}"
        for index in range(count)
    ]
    calls = []
    digest = "sha256:" + "a" * 64
    auditor = buildaudit.BuildAuditor()

    def resolve(reference):
        """Observe individual registry resolutions without network access."""
        calls.append(reference)
        return digest

    monkeypatch.setattr(auditor, "_resolve_base", resolve)
    if count > 16 and not repeated:
        with pytest.raises(buildaudit.BuildAuditError, match="dependency limit"):
            auditor._resolve_bases(bases)
        assert calls == []
    else:
        assert auditor._resolve_bases(bases) == dict.fromkeys(bases, digest)
        assert calls == list(dict.fromkeys(bases))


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
