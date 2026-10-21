"""Every remote repository discovery entrance shares explicit listing admission."""

from contextlib import ExitStack
from uuid import UUID

import pytest
from fastapi import HTTPException
from prompt_workspace_helpers import ORCHESTRATOR, _files, _linked, _put
from test_plugin_runs_api import ADMIN
from test_prompt_lock_order import session as session
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api import prompt_listing_limits as limits
from ge_api.services import prompt_discovery as discovery
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.skill_refinement_drafts import prompt_snapshot
from ge_api.services.skill_refinement_targets import prompt_sources
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(
    "entry", ["read", "tree", "targets", "snapshot", "overlays", "publish"]
)
@pytest.mark.parametrize("capacity", ["owner", "process"])
async def test_repository_entrances_refuse_busy_admission_before_github(
    client,
    session,
    users,
    repo,
    bundle_storage,
    api_app,
    entry,
    capacity,
):
    """Direct callers cannot bypass owner or process admission through open_repo."""
    benchmark, _ = await _linked(client, repo)
    target = UUID(benchmark)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    github = api_app.state.github_app
    base = await workspace.load_base(session, principal, target)
    reads = (repo.blob_reads, repo.tree_reads)
    with ExitStack() as held:
        for index in range(
            limits.MAX_LISTINGS_PER_USER
            if capacity == "owner"
            else limits.MAX_LISTINGS_PER_PROCESS
        ):
            held.enter_context(
                limits.listing_slot(OWNER if capacity == "owner" else f"other-{index}")
            )
        with pytest.raises(HTTPException) as refused:
            if entry == "read":
                await discovery.read_repo(base, github, principal)
            elif entry == "tree":
                await workspace.prompt_tree(session, principal, target, github)
            elif entry == "targets":
                await prompt_sources(session, principal, target, github)
            elif entry == "snapshot":
                await prompt_snapshot(
                    session, bundle_storage, principal, target, github
                )
            elif entry == "overlays":
                await workspace.build_overlays(
                    session,
                    bundle_storage,
                    principal,
                    github,
                    target,
                    key_prefix="admission-test",
                )
            else:
                await workspace.push_pull_request(
                    session, bundle_storage, principal, target, github, "unused"
                )
        assert refused.value.status_code == 429
        assert refused.value.headers == {"Retry-After": "30"}
        assert (repo.blob_reads, repo.tree_reads) == reads
    assert limits._listings_in_flight == {}


async def test_file_and_listing_do_not_acquire_nested_repository_slots(
    client, session, users, repo
):
    """The final free owner slot suffices for admitted file and listing requests."""
    benchmark, _ = await _linked(client, repo)
    with limits.listing_slot(OWNER):
        saved = await _put(client, benchmark, ORCHESTRATOR, b"Edited skill.\n")
        assert saved.status_code == 200, saved.text
        opened = await client.get(
            _files(benchmark, ORCHESTRATOR), headers=as_user(OWNER)
        )
        assert opened.status_code == 200 and opened.content == b"Edited skill.\n"
        listed = await client.get(
            f"/custom-benchmarks/{benchmark}/prompts", headers=as_user(OWNER)
        )
        assert listed.status_code == 200, listed.text
    assert limits._listings_in_flight == {}


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/custom-benchmarks/{benchmark_id}/prompts/overlays"),
        ("get", "/custom-benchmarks/{benchmark_id}/prompts/tree"),
        ("post", "/custom-benchmarks/{benchmark_id}/prompts/pull-request"),
        ("get", "/task-qa/sessions/{session_id}/refinement-targets"),
        ("post", "/task-qa/sessions/{session_id}/refinements"),
        ("post", "/task-qa/sessions/{session_id}/refinements/{refinement_id}/decision"),
    ],
)
async def test_repository_admission_route_schema(api_app, method, path):
    """All newly admitted repository callers document the retryable outcome."""
    assert "429" in api_app.openapi()["paths"][path][method]["responses"]


@pytest.mark.parametrize("outcome", ["failure", "cancel"])
async def test_direct_repository_read_releases_its_slot(
    client, session, users, repo, api_app, monkeypatch, outcome
):
    """The default discovery entrance releases caller admission on both exits."""
    import asyncio

    benchmark, _ = await _linked(client, repo)
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    base = await workspace.load_base(session, principal, UUID(benchmark))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def authorization(*args):
        """Observe the shared slot before the authorized transport proceeds."""
        assert limits._listings_in_flight == {ADMIN: 1}
        entered.set()
        if outcome == "failure":
            raise discovery.SourceUnavailable("no-access", "Access lost")
        await release.wait()

    monkeypatch.setattr(discovery, "authorize_source_access", authorization)
    pending = asyncio.create_task(
        discovery.read_repo(base, api_app.state.github_app, principal)
    )
    await asyncio.wait_for(entered.wait(), 5)
    if outcome == "cancel":
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        with pytest.raises(workspace.WorkspaceRefused, match="Access lost"):
            await pending
    assert limits._listings_in_flight == {}
