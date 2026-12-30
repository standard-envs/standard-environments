"""Draft route and Harbor scaffold contracts."""

from __future__ import annotations

from pathlib import Path

from openapi_contract_support import router_openapi

from ge_api.routers import authoring


def test_shared_scaffold_is_a_schema_valid_canary_bundle(tmp_path: Path) -> None:
    from ge_api.services.bundles import parse_bundle
    from ge_cli_core.harbor.scaffold import build_task_scaffold, write_task_scaffold

    root = tmp_path / "scaffold"
    write_task_scaffold(build_task_scaffold(org="acme", name="canary"), root)

    metadata = parse_bundle(root)

    assert metadata.qualified_name == "acme/canary"
    assert metadata.schema_valid is True
    assert metadata.canary_present is True


def test_draft_collection_supports_listing_and_task_routes_support_edit_and_fork() -> (
    None
):
    """The shared editor starts from an existing task or fork."""
    paths = router_openapi(
        authoring.router, "/drafts", "/tasks/{task_id}/drafts", "/tasks/{task_id}/fork"
    )["paths"]

    assert paths["/drafts"]["get"]["operationId"] == "listAuthoringDrafts"
    assert "post" not in paths["/drafts"]
    assert (
        paths["/tasks/{task_id}/drafts"]["post"]["operationId"]
        == "createAuthoringDraft"
    )
    assert paths["/tasks/{task_id}/fork"]["post"]["operationId"] == "forkAuthoringDraft"
