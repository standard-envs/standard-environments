"""DB-free schema tests verifying STA-349 removed the undated 100,000-item caps."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.schemas import (
    BenchmarkLeaderboardSettingsWrite,
    UploadFileRef,
    UploadSessionCreate,
)
from ge_api.services.upload_sessions import UploadRefused, open_session
from ge_core.bundle import MAX_BUNDLE_ENTRIES
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_upload_session_create_omits_max_items_and_accepts_over_100k() -> None:
    """UploadSessionCreate has minItems=1, no maxItems, and validates 100,001 refs."""
    files_schema: dict[str, Any] = UploadSessionCreate.model_json_schema()[
        "properties"
    ]["files"]
    assert files_schema["minItems"] == 1
    assert "maxItems" not in files_schema

    ref = UploadFileRef(path="task.toml", digest=f"sha256:{'a' * 64}", size=1)
    model = UploadSessionCreate(files=[ref] * 100_001)
    assert len(model.files) == 100_001
    with pytest.raises(ValidationError):
        UploadSessionCreate(files=[])


def test_leaderboard_settings_write_omits_max_items_and_accepts_over_100k() -> None:
    """BenchmarkLeaderboardSettingsWrite allows >100,000 task_ids with no maxItems."""
    task_ids_schema: dict[str, Any] = (
        BenchmarkLeaderboardSettingsWrite.model_json_schema()["properties"]["task_ids"]
    )
    array_variants = [
        variant
        for variant in task_ids_schema.get("anyOf", [])
        if variant.get("type") == "array"
    ]
    assert len(array_variants) == 1
    assert "maxItems" not in array_variants[0]

    item_id = uuid4()
    model = BenchmarkLeaderboardSettingsWrite(
        version="v1",
        task_ids=[item_id] * 100_001,
    )
    assert model.task_ids is not None
    assert len(model.task_ids) == 100_001
    assert (
        BenchmarkLeaderboardSettingsWrite(version="v1", task_ids=None).task_ids is None
    )
    with pytest.raises(ValidationError):
        BenchmarkLeaderboardSettingsWrite.model_validate({"version": "v1"})


def test_checked_in_openapi_omits_100k_caps_on_files_and_task_ids() -> None:
    """Checked-in openapi.json matches the updated schema definitions."""
    openapi = json.loads((REPO_ROOT / "services/api/openapi.json").read_text())
    schemas = openapi["components"]["schemas"]

    upload_files = schemas["UploadSessionCreate"]["properties"]["files"]
    assert upload_files["minItems"] == 1
    assert "maxItems" not in upload_files

    leaderboard_variants = [
        variant
        for variant in schemas["BenchmarkLeaderboardSettingsWrite"]["properties"][
            "task_ids"
        ].get("anyOf", [])
        if variant.get("type") == "array"
    ]
    assert len(leaderboard_variants) == 1
    assert "maxItems" not in leaderboard_variants[0]


@pytest.mark.anyio
async def test_open_session_still_enforces_max_bundle_entries() -> None:
    """open_session refuses lists past MAX_BUNDLE_ENTRIES without touching the DB."""
    session = AsyncMock(spec=AsyncSession)
    storage = AsyncMock(spec=ObjectStorage)
    principal = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
    ref = UploadFileRef(path="task.toml", digest=f"sha256:{'a' * 64}", size=1)
    body = UploadSessionCreate(files=[ref] * (MAX_BUNDLE_ENTRIES + 1))

    with pytest.raises(UploadRefused, match=rf"more than {MAX_BUNDLE_ENTRIES}"):
        await open_session(
            cast(AsyncSession, session),
            cast(ObjectStorage, storage),
            principal,
            body,
        )
    session.execute.assert_not_awaited()
