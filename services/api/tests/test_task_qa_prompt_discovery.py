"""Prompt discovery preserves shared choices within QA's admission contract."""

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import (
    PROMPTS_MANIFEST,
    SKILLS,
    _linked,
    _listing,
    _view,
    committed,
)
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_selection import conversation
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.testing import as_user


@pytest.mark.parametrize("operation", ["create", "update", "send"])
@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("count", [200, 201])
async def test_projected_prompt_capacity_preserves_full_view_and_supports_narrowing(
    client, session, qa, repo, operation, saved, count
):
    """Overflow refuses admission explicitly; user narrowing permits the same action."""
    benchmark, _ = await _linked(client, repo)
    paths = [f"{SKILLS}/bulk-{index:03d}/SKILL.md" for index in range(count)]
    repo.install(
        committed(
            repo,
            files={path: b"# Review the evidence.\n" for path in paths},
            manifest=PROMPTS_MANIFEST,
        )
    )
    picks = f"/custom-benchmarks/{benchmark}/prompts/picks"
    picked = await client.put(
        picks,
        headers=as_user(ADMIN),
        json={"skills": [paths[0].rsplit("/", 1)[0]], "files": []},
    )
    assert picked.status_code == 200, picked.text
    row = await conversation(client, benchmark)
    cleared = await client.delete(picks, headers=as_user(ADMIN))
    assert cleared.status_code == 204, cleared.text
    selected = list(reversed(paths)) if saved else paths
    if saved:
        written = await _view(client, benchmark, {"open_paths": selected}, ADMIN)
        assert written.status_code == 200, written.text
    listing = await _listing(client, benchmark, ADMIN)
    assert listing.status_code == 200, listing.text
    assert [
        file["path"] for skill in listing.json()["skills"] for file in skill["files"]
    ] == paths
    assert listing.json()["view"]["open_paths"] == selected
    assert listing.json()["view"]["saved"] is saved
    before = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TaskQaSession)
        .where(TaskQaSession.benchmark_id == UUID(benchmark))
    )
    message_id = str(uuid4())

    async def mutate():
        """Resubmit the same real action after an explicitly saved narrower view."""
        route = f"/task-qa/sessions/{row['session_id']}"
        if operation == "create":
            return await client.post(
                "/task-qa/sessions",
                headers=as_user(ADMIN),
                json={"benchmark_id": benchmark},
            )
        if operation == "update":
            return await client.put(
                route + "/context",
                headers=as_user(ADMIN),
                json={
                    "expected_revision": row["context_revision"],
                    "context": {
                        "editable_paths": row["context"]["editable_paths"],
                        "prompt_selection": row["context"]["prompt_selection"],
                    },
                },
            )
        return await client.post(
            route + "/messages",
            headers=as_user(ADMIN),
            json={
                "request_id": message_id,
                "message": "Discuss selected prompts",
                "context_revision": row["context_revision"],
            },
        )

    response = await mutate()
    if count > 200:
        assert response.status_code == 409, response.text
        assert "200" in response.json()["detail"]
        assert "Prompts" in response.json()["detail"]
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(TaskQaSession)
                .where(TaskQaSession.benchmark_id == UUID(benchmark))
            )
            == before
        )
        stored = await session.get_one(
            TaskQaSession, UUID(row["session_id"]), populate_existing=True
        )
        assert stored.context == row["context"]
        assert stored.context_revision == row["context_revision"]
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(TaskQaTurn)
                .where(TaskQaTurn.session_id == stored.session_id)
            )
            == 0
        )
        full = await _listing(client, benchmark, ADMIN)
        assert full.status_code == 200, full.text
        assert full.json()["view"]["open_paths"] == selected
        assert full.json()["view"]["saved"] is saved
        selected = selected[:200]
        narrowed = await _view(client, benchmark, {"open_paths": selected}, ADMIN)
        assert narrowed.status_code == 200, narrowed.text
        response = await mutate()
    assert response.status_code == (201 if operation == "create" else 200), (
        response.text
    )
    assert response.json()["context"]["editable_paths"] == selected
    assert response.json()["context"]["prompt_selection"] == selected
    if operation != "send":
        applied = await client.put(
            f"/task-qa/sessions/{response.json()['session_id']}/context",
            headers=as_user(ADMIN),
            json={
                "expected_revision": response.json()["context_revision"],
                "context": {"editable_paths": selected, "prompt_selection": selected},
            },
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["context"]["editable_paths"] == selected


async def test_step_only_repository_defaults_are_executable_prompt_permissions(
    client, session, qa, repo
):
    """Prompts and QA default to actual step instructions without synthetic roots."""
    for folder in repo.folders.values():
        (folder / "instruction.md").unlink()
        config = folder / "task.toml"
        config.write_text(config.read_text() + '\n[[steps]]\nname = "review"\n')
        instruction = folder / "steps/review/instruction.md"
        instruction.parent.mkdir(parents=True)
        instruction.write_text("Execute step review.\n")
    repo.install()
    benchmark, _ = await _linked(client, repo, manifest=None)
    listing = await _listing(client, benchmark, ADMIN)
    assert listing.status_code == 200, listing.text
    expected = [
        path for task in listing.json()["tasks"] for path in task["instruction_paths"]
    ]
    assert len(expected) == len(repo.folders)
    assert all(path.endswith("/steps/review/instruction.md") for path in expected)
    assert listing.json()["view"]["open_paths"] == expected
    row = await conversation(client, benchmark)
    assert row["context"]["editable_paths"] == expected
    _, _, _, value = await read_selected(client, session, row, expected[0])
    assert value["content"] == "Execute step review.\n"
