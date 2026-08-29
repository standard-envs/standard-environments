"""Submit-time refusals for the gcpbatch lane (ticket 121)."""

from __future__ import annotations

from pathlib import Path

from ge_api.services.sandbox import task_regrade_reasons

BASE = """schema_version = "1.4"
[task]
name = "t"
version = "1.0.0"
description = "d"
authors = []
keywords = []
[metadata]
"""


def test_separate_verifier_without_steps_is_accepted() -> None:
    toml = BASE + '[verifier]\nenvironment_mode = "separate"\n'
    assert task_regrade_reasons(toml) == []


def test_shared_verifier_and_steps_are_named() -> None:
    toml = BASE + '[[steps]]\nname = "a"\n'
    reasons = task_regrade_reasons(toml)
    assert any("[[steps]]" in r for r in reasons)
    assert any("shared mode" in r for r in reasons)


def test_prebuilt_image_is_a_mapping_concern_not_a_regrade_refusal() -> None:
    toml = BASE + (
        '[environment]\ndocker_image = "apex-agents-env:0.2.0"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )
    assert task_regrade_reasons(toml) == []


def test_local_image_references_collects_docker_image_and_from_lines(tmp_path) -> None:
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "tests").mkdir()
    (tmp_path / "task.toml").write_text(
        BASE + '[environment]\ndocker_image = "ge-minimal:0.1.0"\n'
    )
    (tmp_path / "tests" / "Dockerfile").write_text(
        "FROM ge-verifier:0.4.0\nCOPY . /tests\n"
        "FROM --platform=linux/amd64 us-east1-docker.pkg.dev/p/ge/x@sha256:"
        + "a" * 64
        + "\n"
    )
    assert local_image_references(tmp_path) == ["ge-minimal:0.1.0", "ge-verifier:0.4.0"]


async def test_registry_image_map_reads_only_registry_digest_rows(session) -> None:
    from ge_api.db.tables.catalog import EnvironmentImage
    from ge_api.services.sandbox import registry_image_map
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    session.add(
        EnvironmentImage(
            reference="ge-minimal:0.1.0",
            repository="us-east1-docker.pkg.dev/p/ge/ge-minimal",
            tag="0.1.0",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "b" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    session.add(
        EnvironmentImage(
            reference="ge-verifier:0.4.0",
            repository="ge-verifier",
            tag="0.4.0",
            registry_host=None,
            resolved_digest="sha256:" + "c" * 64,
            digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    mapping, unmapped = await registry_image_map(
        session, ["ge-minimal:0.1.0", "ge-verifier:0.4.0"]
    )
    assert mapping == {
        "ge-minimal:0.1.0": "us-east1-docker.pkg.dev/p/ge/ge-minimal@sha256:" + "b" * 64
    }
    assert unmapped == ["ge-verifier:0.4.0"]


def test_multi_stage_from_names_are_not_images(tmp_path: Path) -> None:
    from ge_api.services.sandbox import local_image_references

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "Dockerfile").write_text(
        "FROM ace-food-grader:0.1.0 AS base\n"
        "FROM --platform=linux/amd64 BASE\n"
        "FROM scratch\n"
        "COPY . /tests/\n"
    )
    assert local_image_references(tmp_path) == ["ace-food-grader:0.1.0"]


def test_gcpbatch_selection_needs_only_the_provider() -> None:
    from ge_api.schemas import SandboxSelection

    selection = SandboxSelection(provider="gcpbatch")
    assert selection.kwargs() == {}
    explicit = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
    assert explicit.kwargs() == {"project_id": "p", "region": "r"}
    spot = SandboxSelection(
        provider="gcpbatch", machine_type="n2-standard-4", provisioning_model="SPOT"
    )
    assert spot.kwargs() == {
        "machine_type": "n2-standard-4",
        "provisioning_model": "SPOT",
    }
