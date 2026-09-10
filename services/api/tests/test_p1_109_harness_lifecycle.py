"""Isolation guards for the retained API shared-cache harness."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from p1_109_harness import (
    DATABASE_NAME,
    DEFAULT_DSN,
    P1109Harness,
    validated_database_url,
)


def test_child_environment_overrides_ambient_nonlocal_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_ENVIRONMENT_NAME", "production")
    monkeypatch.setenv("GE_STORAGE__BACKEND", "gcs")
    monkeypatch.setenv("GE_STORAGE__ROOT", str(tmp_path / "wrong-blobs"))
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    monkeypatch.setenv("GE_IDENTITY__DEV_HEADER", "X-Ambient-User")
    monkeypatch.setenv("GE_IDENTITY__DEV_DEFAULT_USER_ID", "ambient-user")
    monkeypatch.setenv(
        "GE_IDENTITY__DEV_FIXTURES_PATH", str(tmp_path / "wrong-principals.json")
    )
    monkeypatch.setenv("GE_RUNNER__ENVIRONMENT", "gcpbatch")
    monkeypatch.setenv("GE_RUNNER__WORK_DIR", str(tmp_path / "wrong-runs"))
    monkeypatch.setenv("GE_QUEUE__BACKEND", "postgres")
    monkeypatch.setenv("GE_METER__BACKEND", "litellm")
    monkeypatch.setenv("GE_SECRETS__BACKEND", "gcp")
    harness = P1109Harness(DEFAULT_DSN)
    try:
        environment = harness._base_environment()
        root = harness.storage_root
        assert environment["GE_ENVIRONMENT_NAME"] == "local"
        assert environment["GE_STORAGE__BACKEND"] == "local"
        assert environment["GE_STORAGE__ROOT"] == str(root / "blobs")
        assert environment["GE_IDENTITY__BACKEND"] == "dev_header"
        assert environment["GE_IDENTITY__DEV_HEADER"] == "X-Dev-User"
        assert environment["GE_IDENTITY__DEV_DEFAULT_USER_ID"] == "dev-contributor"
        fixtures_path = Path(environment["GE_IDENTITY__DEV_FIXTURES_PATH"])
        assert fixtures_path.is_relative_to(root)
        fixture_ids = {
            item["user_id"] for item in json.loads(fixtures_path.read_text())
        }
        assert fixture_ids == {
            "dev-admin",
            "dev-contributor",
            "dev-lab",
            "dev-reviewer",
        }
        assert environment["GE_RUNNER__ENVIRONMENT"] == "docker"
        assert environment["GE_RUNNER__WORK_DIR"] == str(root / "runs")
        assert environment["GE_QUEUE__BACKEND"] == "memory"
        assert environment["GE_METER__BACKEND"] == "noop"
        assert environment["GE_SECRETS__BACKEND"] == "file"
        assert environment["GE_SECRETS__ROOT"] == str(root / "secrets")
    finally:
        shutil.rmtree(harness.storage_root)


def test_database_validator_requires_the_env_derived_harness_database() -> None:
    unique_name = f"{DATABASE_NAME}_unrelated"
    assert validated_database_url(DEFAULT_DSN).database == DATABASE_NAME
    with pytest.raises(ValueError, match=f"expected {DATABASE_NAME!r}"):
        validated_database_url(
            f"postgresql+asyncpg://ge:ge@127.0.0.1:5432/{unique_name}"
        )
