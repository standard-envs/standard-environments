"""Static authoring preserves declarations whose repository context is captured elsewhere."""

import json
from copy import deepcopy

import pytest
import sqlalchemy as sa
import test_repo_imports_api as repository_fixtures
from test_human_reviews import DESCRIPTOR

from ge_api.authoring_schemas import AuthoringCompileRequest
from ge_api.db.tables import RepoImportTask, Task
from ge_api.services.authoring import (
    compile_draft,
    create_or_resume_draft,
    create_or_resume_fork_draft,
    read_draft_file,
    seed_draft_gate_projection,
)
from ge_api.services.bundles import BundleError, parse_bundle
from ge_api.testing import write_bundle
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.ports.identity import Principal, Role

repo = repository_fixtures.repo


@pytest.mark.parametrize("fork", [False, True], ids=["successor", "fork"])
async def test_imported_repository_defaults_allow_static_draft_instruction_edits(
    client, session, users, repo, bundle_storage, fork
) -> None:
    """Real imports remain editable while strict bundle resolution still needs context."""
    for folder in repo.folders.values():
        task_toml = folder / "task.toml"
        source = task_toml.read_text()
        assert source.count("[metadata.ge]\n") == 1
        task_toml.write_text(
            source.replace(
                "[metadata.ge]\n",
                "[metadata.ge]\nhuman_review_enabled = true\n",
                1,
            )
        )
    declaration = "\n".join(
        [
            "\n[review]",
            "version = 1",
            'renderer = "html_revision"',
            'machine_result_role = "execution_integrity"',
            "[review.defaults]",
            *(f"{key} = {json.dumps(value)}" for key, value in DESCRIPTOR.items()),
        ]
    )
    repo.install(
        {
            f"GET {repository_fixtures.REPO}/contents/ge.toml": (
                200,
                repository_fixtures._manifest_at("evals/tasks", declaration.encode()),
            )
        }
    )
    source_id = await repository_fixtures._source(client)
    response = await repository_fixtures._import(client, source_id)
    assert response.status_code == 202, response.text
    [imported] = await repository_fixtures._imports(client, source_id)
    assert imported["human_review_task_count"] == 2, imported
    row = await session.scalar(
        sa.select(RepoImportTask)
        .where(RepoImportTask.import_id == imported["import_id"])
        .order_by(RepoImportTask.path)
        .limit(1)
    )
    assert row is not None and row.task_id is not None
    task = await session.get(Task, row.task_id)
    assert task is not None
    captured = deepcopy(row.review_snapshot)
    principal = Principal(user_id=task.contributor_id, role=Role.CONTRIBUTOR)
    if fork:
        created = await create_or_resume_fork_draft(
            session,
            bundle_storage,
            principal,
            task.task_id,
            org=task.org,
            name="review-copy",
        )
        draft = created.draft
    else:
        draft = await create_or_resume_draft(
            session, bundle_storage, principal, task.task_id
        )
    await seed_draft_gate_projection(
        session,
        bundle_storage,
        principal,
        draft.draft_id,
        draft.current_revision_id,
    )
    result = await compile_draft(
        session,
        bundle_storage,
        principal,
        draft.draft_id,
        AuthoringCompileRequest.model_validate(
            {
                "expected_revision_id": draft.current_revision_id,
                "schema_digest": task_authoring_schema()["schema_digest"],
                "file_mutations": [
                    {
                        "op": "write_text",
                        "path": "instruction.md",
                        "content": "Review the revised instruction.\n",
                    }
                ],
            }
        ),
        persist=True,
    )
    assert result.changed and result.draft.sequence == 2
    assert result.config["metadata"]["ge"]["human_review_enabled"] is True
    assert "human_review" not in result.config["metadata"]
    assert result.config["task"]["name"] == f"{draft.org}/{draft.name}"
    saved = await read_draft_file(
        session, bundle_storage, principal, draft.draft_id, "instruction.md"
    )
    assert saved.content == "Review the revised instruction.\n"
    await session.refresh(row)
    assert row.review_snapshot == captured


def test_static_bundle_review_deferral_preserves_strict_default(tmp_path) -> None:
    """Only an explicit static-authoring request defers repository enablement."""
    root = write_bundle(tmp_path)
    with (root / "task.toml").open("a") as target:
        target.write("\n[metadata.ge]\nhuman_review_enabled = true\n")
    assert parse_bundle(root, allow_unresolved_review_defaults=True).schema_valid
    with pytest.raises(BundleError, match="requires a human review descriptor"):
        parse_bundle(root)


@pytest.mark.parametrize(
    "declaration",
    [
        '[metadata.ge]\nhuman_review_enabled = "true"\n',
        "[metadata.human_review]\nversion = 88\n",
    ],
)
def test_static_bundle_review_deferral_still_rejects_invalid_inline_metadata(
    tmp_path, declaration
) -> None:
    """Static bundle checks still enforce recognized types and complete descriptors."""
    root = write_bundle(tmp_path)
    with (root / "task.toml").open("a") as target:
        target.write("\n" + declaration)
    with pytest.raises(BundleError, match="invalid human review declaration"):
        parse_bundle(root, allow_unresolved_review_defaults=True)
