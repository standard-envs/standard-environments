"""Create/resume contract for a new task's private authoring draft."""

from __future__ import annotations

from pathlib import Path

from openapi_contract_support import router_openapi

from ge_api.routers import authoring


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in response.headers["vary"].lower()


def test_shared_scaffold_is_a_schema_valid_canary_bundle(tmp_path: Path) -> None:
    from ge_api.services.bundles import parse_bundle
    from ge_cli_core.harbor.scaffold import build_task_scaffold, write_task_scaffold

    root = tmp_path / "scaffold"
    write_task_scaffold(build_task_scaffold(org="acme", name="canary"), root)

    metadata = parse_bundle(root)

    assert metadata.qualified_name == "acme/canary"
    assert metadata.schema_valid is True
    assert metadata.canary_present is True


def test_post_drafts_openapi_is_explicit_and_stable() -> None:
    """New-task draft creation keeps an explicit operationId and error responses."""
    operation = router_openapi(authoring.router, "/drafts")["paths"]["/drafts"]["post"]

    assert operation["operationId"] == "createNewAuthoringDraft"
    assert operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert set(operation["responses"]) >= {"200", "401", "403", "409", "422", "503"}
    assert operation["responses"]["403"]["content"]["application/json"]["schema"]
