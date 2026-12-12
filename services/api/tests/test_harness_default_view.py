"""`view=default` on the tree route: the view a bare source page opens on, read once."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request

from ge_api import deps
from ge_api.routers import harnesses
from ge_api.services import harness_catalog

# Review finding (an API-only checkout has no web/) does not hold: API tests run from
# the whole repo, and others read web/ files so (test_compute_usage_bill_day_web.py).
ROWS = json.loads(
    (Path(__file__).parents[3] / "web/src/data/harness-default-views.json").read_text()
)


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row["view"])
def test_default_view_matches_the_table_the_web_reads(monkeypatch, row):
    """The API picks each case's view as `defaultHarnessView` does, from one table."""
    reasons = {
        "original": row["originalUnavailable"],
        "adapter": row["adapterUnavailable"],
    }
    monkeypatch.setattr(harness_catalog, "catalog_item", lambda name: name)
    monkeypatch.setattr(
        harness_catalog, "_unavailable", lambda item, view: reasons[view]
    )
    assert harness_catalog.default_view("example") == (
        row["view"],
        reasons[row["view"]],
    )


@pytest.fixture
def tree_app(monkeypatch):
    """The real tree route, recording each `source_tree` call."""
    app = FastAPI()
    app.include_router(harnesses.router)
    calls: list[tuple[str, str]] = []

    async def principal(request: Request):
        """One signed-in reader."""
        return SimpleNamespace(user_id="alice")

    def unused():
        """No session is read before `source_tree`, which is replaced below."""
        return None

    async def tree(session, client, name, view, refresh=False, revision=None):
        """Answer the view asked for and record it."""
        calls.append((name, view))
        return harnesses.SourceTree(
            repository="example/harness",
            revision="a" * 40,
            paths=["main.py"],
            entrypoints=["main.py"],
            view=view,
        )

    class NoUpstream:
        """An upstream client the reason answer must never open."""

        def __init__(self, *args, **kwargs):
            """Fail the request that opened one."""
            raise AssertionError("an upstream client was opened")

    app.dependency_overrides[deps.get_current_user] = principal
    app.dependency_overrides[deps.get_session] = unused
    monkeypatch.setattr(harnesses, "source_tree", tree)
    app.state.calls = calls
    app.state.no_upstream = NoUpstream
    return app


async def get(app, url):
    """One request through the app."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(url)


@pytest.mark.parametrize("view", ["original", "adapter"])
async def test_default_reads_the_tree_of_the_view_it_picks(monkeypatch, tree_app, view):
    """A browsable default answers that view's tree, naming the view."""
    monkeypatch.setattr(harnesses, "default_view", lambda name: (view, None))
    response = await get(tree_app, "/harnesses/example/tree?view=default")
    assert response.status_code == 200
    assert response.json()["view"] == view
    assert tree_app.state.calls == [("example", view)]


async def test_default_with_no_source_answers_its_reason_and_reads_nothing(
    monkeypatch, tree_app
):
    """Nothing to browse answers 200 with the reason and opens no upstream client."""
    reason = "Browse the upstream source at https://huggingface.co/datasets/example"
    monkeypatch.setattr(harnesses, "default_view", lambda name: ("original", reason))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tree_app), base_url="http://test"
    ) as client:
        monkeypatch.setattr(harnesses.httpx, "AsyncClient", tree_app.state.no_upstream)
        response = await client.get("/harnesses/pathology-json-agent/tree?view=default")
    assert response.status_code == 200
    assert response.json() == {"view": "original", "unavailable": reason}
    assert tree_app.state.calls == []


async def test_default_for_an_unknown_harness_is_not_found(monkeypatch, tree_app):
    """Only a missing harness 404s under `default`."""

    def missing(name):
        """The catalog has no such harness."""
        raise LookupError("Harness not found")

    monkeypatch.setattr(harnesses, "default_view", missing)
    response = await get(tree_app, "/harnesses/nope/tree?view=default")
    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Harness not found"},
    )
    assert tree_app.state.calls == []


async def test_an_omitted_view_still_reads_the_original(monkeypatch, tree_app):
    """Clients that send no view keep reading the original, never the default."""
    monkeypatch.setattr(harnesses, "default_view", lambda name: ("adapter", None))
    response = await get(tree_app, "/harnesses/example/tree")
    assert response.status_code == 200
    assert tree_app.state.calls == [("example", "original")]
