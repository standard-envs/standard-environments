"""Linear access through an admitted job, a local vault and a loopback provider."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fastapi import FastAPI
from google_identity_support import JOB, SERVICE, settings, token
from refinement_store_support import NOW
from test_internal_refinement import FIRST, KEY, SECOND
from test_refinement_access import CODEX, App
from test_refinement_access import app as app  # noqa: F401 -- fixture
from test_refinement_linear import _ask, _select
from test_workflow_archive import PREFIX, TRACES, World, _unzipped

from ge_api import deps
from ge_api.db.tables import (
    PluginSettings,
    RefinementRound,
    TraceFolder,
    UserCredential,
    UserPluginCredential,
    WorkflowRepository,
)
from ge_api.routers import internal_refinement
from ge_api.services import refinement_linear
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.models.service_providers import SERVICE_PROVIDERS

TARGETS = [
    "EX-2",
    "https://linear.app/example/issue/EX-2/example",
    "EX-2",
    "https://elsewhere.example/issue/EX-2",
    "ex-2",
    "https://linear.app/example/issue/EX-2/example#comment-abc",
    "https://linear.app/example/issue/EX-2/example?x=1",
]
ISSUE = str(UUID(int=543))
PATH = f"/{FIRST}/linear"
MATERIAL = "synthetic-provider-material-1757"


def _body(slot: int = 1, operation: str = "read") -> dict[str, Any]:
    """The engine numbers the original list from one and hashes its compact JSON."""
    encoded = json.dumps(TARGETS, ensure_ascii=False, separators=(",", ":")).encode()
    return dict(
        operation=operation,
        slot=slot,
        targets_sha256=hashlib.sha256(encoded).hexdigest(),
    )


class Linear:
    """The replies, observed destinations and mutations of the local provider."""

    def __init__(self, app: App, folder: Path) -> None:
        """Start with a two-page issue and one usable credential."""
        self.app = app
        self.calls: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []
        self.mode = ""
        self.api = FastAPI()
        self.api.include_router(internal_refinement.router)
        store = LocalNamedObjectStore(folder / "traces")
        self.api.dependency_overrides = {
            deps.get_session: lambda: app.store,
            deps.get_api_config: lambda: settings(),
            deps.get_services: lambda: SimpleNamespace(secrets=app.secrets),
            deps.get_workflow_trace_store: lambda: store,
        }

    async def call(
        self,
        path: str,
        body: dict[str, Any],
        *,
        key: str | None = KEY,
        account: str = JOB,
    ) -> httpx.Response:
        """Call the job route with a signed test identity and the supplied key."""
        self.app.store.expire_all()
        headers = {"authorization": f"Bearer {token(email=account)}"}
        if key is not None:
            headers["x-refinement-job-key"] = key
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.api), base_url="http://test"
        ) as client:
            return await client.post(
                f"/internal/refinement/jobs{path}", json=body, headers=headers
            )

    async def answer(self, request: web.Request) -> web.Response:
        """Emulate a provider including failures after accepting a comment."""
        body = await request.json()
        self.calls.append(body)
        assert request.headers["Authorization"] == MATERIAL
        assert not self.app.store.connected
        variables = body["variables"]
        if "input" in variables:
            posted = variables["input"]
            self.posts.append(posted)
            if self.mode == "lost":
                assert request.transport
                request.transport.close()
            if self.mode == "denied":
                return web.Response(status=403, text=MATERIAL)
            comment = {"id": posted["id"], "issue": {"id": ISSUE}}
            return web.json_response(
                {"data": {"commentCreate": {"success": True, "comment": comment}}}
            )
        more = variables.get("after") is None
        issue = {
            "id": ISSUE,
            "identifier": "EX-2",
            "url": TARGETS[1],
            "archivedAt": None,
            "trashed": False,
            "title": "Example",
            "description": "Notes " + MATERIAL,
            "state": {"name": "Started"},
            "comments": {
                "nodes": [{"body": "First" if more else "Next " + MATERIAL}],
                "pageInfo": {"hasNextPage": more, "endCursor": "next"},
            },
        }
        result: dict[str, Any] = {"data": {"issue": issue}}
        if self.mode == "partial":
            result["errors"] = [{"message": MATERIAL}]
        if self.mode == "redirect":
            return web.Response(status=307, headers={"Location": "/graphql"})
        if self.mode == "moved":
            issue["url"] = "https://linear.app/another/issue/EX-2"
        if self.mode == "changed":
            issue["identifier"] = "EX-3"
        if self.mode == "revoked" and (not more or "after" not in variables):
            self.app.store.rows.remove(self.app.store.of(UserPluginCredential)[0])
        return web.json_response(result, headers={"X-Private": MATERIAL})


@pytest.fixture
async def provider(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[Linear]:
    """Admit a planner with an owner's selected key and serve its upstream locally."""
    await app.codex()
    _, key = _select(app)
    key.secret_ref = await app.secrets.put(MATERIAL)
    assert (await _ask(app, linear_targets=TARGETS)).status_code == 200
    fake = Linear(app, tmp_path)
    upstream = web.Application()
    upstream.router.add_post("/graphql", fake.answer)
    async with TestServer(upstream) as server:
        row = replace(
            SERVICE_PROVIDERS["linear"], identity_url=str(server.make_url("/graphql"))
        )
        monkeypatch.setattr(refinement_linear, "SERVICE_PROVIDERS", {"linear": row})
        yield fake


@pytest.mark.parametrize("slot", [4, 5, 6, 7, 8])
async def test_unlisted_slot_never_reaches_linear(provider: Linear, slot: int) -> None:
    """A planner cannot use an unsupported reference or missing slot."""
    answer = await provider.call(PATH, _body(slot))
    assert answer.status_code == 403
    assert answer.json()["detail"]["code"] == "no-access"
    assert provider.calls == []


async def test_read_pinned_issue(provider: Linear, caplog) -> None:
    """Resolve a URL locally, follow comment cursors by UUID and mask the key."""
    response = await provider.call(PATH, _body(2))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert MATERIAL not in response.text + caplog.text + str(response.headers)
    assert [c["variables"] for c in provider.calls] == [
        {"id": "EX-2", "after": None},
        {"id": ISSUE, "after": "next"},
    ]
    data = response.json()
    assert data.pop("description").startswith("Notes [redacted")
    first, second = data.pop("comments")
    assert first == "First" and second.startswith("Next [redacted")
    assert data == {"identifier": "EX-2", "state": "Started", "title": "Example"}


@pytest.mark.parametrize(
    "mode,status",
    [
        ("partial", 503),
        ("redirect", 503),
        ("changed", 403),
        ("moved", 403),
        ("revoked", 403),
    ],
)
async def test_no_partial_or_stale_read(provider: Linear, mode, status, caplog) -> None:
    """Reject provider failures, mismatched targets and revoked access."""
    provider.mode = mode
    response = await provider.call(PATH, _body(2))
    assert response.status_code == status
    assert MATERIAL not in response.text + caplog.text
    assert "Example" not in response.text
    assert len(provider.calls) == (2 if mode == "revoked" else 1)


@pytest.mark.parametrize(
    "change",
    [
        "service",
        "missing",
        "wrong",
        "expired",
        "ended",
        "owner",
        "inactive",
        "plugin",
        "folder",
        "unlinked",
        "rotation",
        "deleted",
        "clear",
        "digest",
        "eval",
        "empty",
        "omitted",
        "no_key",
    ],
)
async def test_scope_changes_deny_before_dispatch(
    app: App, provider: Linear, change
) -> None:
    """A stale admission, key, target list or live permission stops the next call."""
    body = _body()
    kwargs: dict[str, Any] = {}
    row = app.store.of(RefinementRound)[0]
    link = app.store.of(WorkflowRepository)[0]
    pick = app.store.of(UserPluginCredential)[0]
    if change == "service":
        kwargs["account"] = SERVICE
    elif change in ("wrong", "missing"):
        kwargs["key"] = "other" if change == "wrong" else None
    elif change == "ended":
        app.job().ended_at = NOW
    elif change == "expired":
        app.job().admitted_at = NOW.replace(year=2000)
    elif change == "owner":
        app.store.of(TraceFolder)[0].owner_id = "someone-else"
    elif change == "inactive":
        app.active = False
    elif change == "plugin":
        app.store.rows.append(
            PluginSettings(plugin="workflow-refinement", launch="off", updated_at=NOW)
        )
    elif change == "folder":
        link.folder = "another"
    elif change == "unlinked":
        app.store.rows.remove(link)
    elif change == "rotation":
        saved = await app.store.get(UserCredential, pick.credential_id)
        saved.secret_ref = await app.secrets.put("replacement-synthetic-material")
    elif change == "deleted":
        assert row.linear_secret_ref
        await app.secrets.delete(row.linear_secret_ref)
    elif change == "clear":
        app.store.rows.remove(pick)
    elif change == "digest":
        body["targets_sha256"] = "a" * 64
    elif change == "eval":
        app.role("planner").role = "builder"
    elif change in ("empty", "omitted"):
        row.linear_targets = [] if change == "empty" else None
    else:
        row.linear_credential_id = row.linear_secret_ref = None
    response = await provider.call(PATH, body, **kwargs)
    expected = {
        "missing": 404,
        "wrong": 404,
        "expired": 409,
        "ended": 409,
        "owner": 404,
        "folder": 409,
        "unlinked": 409,
        "deleted": 503,
    }
    assert response.status_code == expected.get(change, 403)
    assert provider.calls == []


@pytest.mark.parametrize(
    "fields",
    [
        {"operation": "create"},
        {"body": "arbitrary"},
        {"issueId": ISSUE},
        {"query": "viewer"},
        {"slot": True},
        {"slot": "1"},
        {"slot": 0},
    ],
)
async def test_closed_request(provider: Linear, fields) -> None:
    """Reject caller text, destinations, queries and coerced slot numbers."""
    assert (
        await provider.call(PATH, _body(operation="report") | fields)
    ).status_code == 422
    assert provider.calls == []


async def test_reports_are_per_phase_and_issue(app: App, provider: Linear) -> None:
    """Parallel requests and alias slots share one report, builders get their own."""
    async with asyncio.timeout(3):
        replies = await asyncio.gather(
            *(provider.call(PATH, _body(n, "report")) for n in (1, 2))
        )
    statuses = [reply.json()["status"] for reply in replies]
    assert statuses.count("posted") == 1
    assert (await provider.call(PATH, _body(3, "report"))).json() == {
        "status": "duplicate"
    }
    assert (
        await _ask(app, SECOND, roles={"builder": CODEX}, may_write=True)
    ).status_code == 200
    assert (await provider.call(f"/{SECOND}/linear", _body(1, "report"))).json() == {
        "status": "posted"
    }
    assert len(provider.posts) == 2
    for posted, phase in zip(provider.posts, ("planning", "build"), strict=True):
        assert UUID(posted.pop("id")).version == 4
        assert posted == {
            "issueId": ISSUE,
            "body": f"Automated workflow refinement update: {phase} started.",
            "doNotSubscribeToIssue": True,
        }


async def test_retry_after_pre_send_refusal(
    app: App, provider: Linear, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-selecting the pinned key permits a first send after a pre-send refusal."""
    pick = app.store.of(UserPluginCredential)[0]
    store = provider.api.dependency_overrides[deps.get_workflow_trace_store]()
    write = store.write_new

    async def clear_selection(name: str, data: bytes) -> bool:
        """Clear the key while the app waits for the reservation."""
        won = await write(name, data)
        app.store.rows.remove(pick)
        return won

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_new", clear_selection)
        answer = await provider.call(PATH, _body(1, "report"))
    assert answer.status_code == 403 and provider.posts == []
    app.store.rows.append(pick)
    assert (await provider.call(PATH, _body(2, "report"))).json() == {
        "status": "posted"
    }
    assert (await provider.call(PATH, _body(1, "report"))).json() == {
        "status": "duplicate"
    }
    assert len(provider.posts) == 1


@pytest.mark.parametrize("mode", ["lost", "denied", "revoked"])
async def test_report_failures_do_not_resend(provider: Linear, mode, caplog) -> None:
    """A lost mutation reply must not generate a second post on retry."""
    provider.mode = mode
    answer = await provider.call(PATH, _body(1, "report"))
    assert MATERIAL not in answer.text + caplog.text
    if mode == "revoked":
        assert answer.status_code == 403 and provider.posts == []
        return
    if mode == "denied":
        assert answer.status_code == 403
    else:
        assert answer.json() == {"status": "unknown"}
    assert (await provider.call(PATH, _body(2, "report"))).json() == {
        "status": "unknown"
    }
    assert len(provider.posts) == 1


async def test_workflow_zip_excludes_report_markers(tmp_path: Path) -> None:
    """Exclude reservations and confirmations without dropping the run files."""
    world = World(tmp_path)
    await world.fill()
    marker = PREFIX + "_refinement/linear/" + "a" * 64
    await world.traces.write_new(marker, b"{}")
    await world.traces.write_new(marker + ".posted", b"{}")
    files = _unzipped(await world.get())
    assert {n for n in files if n.startswith("traces/")} == {
        f"traces/{n}" for n in TRACES
    }
    assert f"(files: {len(TRACES)})".encode() in files["README.md"]
