"""What a page is told of a round's pull request, asked of a stand-in GitHub."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from selected_reads_support import selected_rows

from ge_api import deps
from ge_api.db.tables import (
    RefinementRound,
    RepoSource,
    TraceFolder,
    TraceFolderShare,
)
from ge_api.routers import refinement
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_core.github_app import GithubApp, GithubAppConfig
from ge_core.ports.identity import Principal, Role

NOW = datetime(2026, 12, 23, tzinfo=UTC)
WORKFLOW, OTHER_WORKFLOW = UUID(int=1), UUID(int=2)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
ROUND = "run-0123456789abcdef"
ASKED = f"/refinement/workflows/{WORKFLOW}/rounds/{ROUND}/pull-request"
LINK = "https://github.com/acme/widget/pull/7"
MERGED = {"state": "closed", "merged": True, "merged_at": "2026-12-23T10:00:00Z"}


def _pem(key: Any) -> str:
    """A private key as text."""
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


CLAIM_KEY = _pem(Ed25519PrivateKey.generate())
APP = GithubAppConfig(
    app_id=1,
    slug="app",
    private_key=_pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
    client_id="id",
    client_secret="secret",
)


def _source(number: int, full_name: str) -> RepoSource:
    """One repository the owner connected."""
    return RepoSource(
        source_id=UUID(int=number),
        owner_id=OWNER.user_id,
        installation_id=11,
        github_repo_id=number,
        full_name=full_name,
        default_branch="main",
        github_user_id=33,
    )


def _round(workflow_id: UUID, source: RepoSource) -> RefinementRound:
    """The app's row of a round of *workflow_id* that worked on *source*."""
    return RefinementRound(
        round_id=UUID(int=100 + source.github_repo_id),
        workflow_id=workflow_id,
        user_id=OWNER.user_id,
        source_id=source.source_id,
        github_repo_id=source.github_repo_id,
        full_name=source.full_name,
        created_at=NOW,
    )


class World:
    """The app over stored rows, a service holding one round, and GitHub."""

    def __init__(self) -> None:
        """This workflow's round worked on `Acme/Widget`, another's on `acme/other`."""
        widget, other = _source(22, "Acme/Widget"), _source(23, "acme/other")
        self.rows: list[Any] = [
            TraceFolder(
                folder_id=WORKFLOW,
                owner_id=OWNER.user_id,
                name="Nightly",
                created_at=NOW,
            ),
            TraceFolderShare(folder_id=WORKFLOW, user_id=SHAREE.user_id),
            widget,
            other,
            _round(WORKFLOW, widget),
            _round(OTHER_WORKFLOW, other),
        ]
        self.record = {"round": ROUND, "state": "opened", "url": LINK}
        self.pull: dict[str, Any] = {"state": "open", "merged": False}
        self.permission = "write"
        #: What GitHub says instead, by `METHOD path`: a status, an error raised, or
        #: the body of a 200.
        self.refusals: dict[str, int | str | type[Exception]] = {}
        self.made: list[str] = []
        self.ended: list[str] = []
        self.log: list[str] = []
        self.sent: list[httpx.Request] = []
        self.asked_service: list[str] = []

    async def execute(self, statement: Any) -> Any:
        """The rows read."""
        return selected_rows(statement, self.rows, now=NOW)

    async def scalar(self, statement: Any) -> Any:
        """The first value of the rows read."""
        found = selected_rows(statement, self.rows, now=NOW)
        return found[0][0] if found else None

    async def commit(self) -> None:
        """Record that the connection went back."""
        self.log.append("commit")

    def _service(self, request: httpx.Request) -> httpx.Response:
        """The service's document of the round."""
        self.asked_service.append(request.url.path)
        return httpx.Response(200, json={"format": 1, "pull_requests": [self.record]})

    def _github(self, request: httpx.Request) -> httpx.Response:
        """GitHub: a token is named for the permissions it was asked for."""
        self.sent.append(request)
        self.log.append("github")
        asked = f"{request.method} {request.url.path}"
        refusal = self.refusals.get(asked)
        if isinstance(refusal, str):
            return httpx.Response(200, text=refusal)
        if refusal is not None and not isinstance(refusal, int):
            raise refusal("GitHub did not answer")
        if asked == "DELETE /installation/token":
            self.ended.append(request.headers["authorization"].removeprefix("Bearer "))
            return httpx.Response(204)
        if asked.endswith("/access_tokens"):
            wanted = json.loads(request.content)["permissions"]
            name = ",".join(f"{key}={wanted[key]}" for key in sorted(wanted))
            if refusal is not None and "pull_requests" in wanted:
                return httpx.Response(refusal, json={})
            self.made.append(name)
            return httpx.Response(201, json={"token": name})
        if refusal is not None:
            return httpx.Response(refusal, json={})
        repository = {
            "id": 22,
            "full_name": "Acme/Widget",
            "default_branch": "main",
            "private": True,
        }
        answers: dict[str, dict[str, Any]] = {
            "GET /repositories/22": repository,
            "GET /user/33": {"login": "octo"},
            "GET /repos/Acme/Widget/collaborators/octo/permission": {
                "permission": self.permission
            },
            "GET /repos/Acme/Widget/pulls/7": {
                "number": 7,
                "html_url": LINK,
                **self.pull,
            },
        }
        return httpx.Response(200, json=answers[asked])

    def read_the_pull_request(self) -> list[httpx.Request]:
        """The calls that read a pull request."""
        return [sent for sent in self.sent if "/pulls/" in sent.url.path]

    async def get(self, who: Principal = OWNER, asked: str = ASKED) -> httpx.Response:
        """What one person's page is told."""
        settings = ApiSettings(
            _env_file=None,
            refinement_service_url="http://refinement.test",
            refinement_claim_private_key=CLAIM_KEY,
        )
        github = httpx.AsyncClient(transport=httpx.MockTransport(self._github))
        app = FastAPI()
        app.include_router(refinement.router)
        app.state.api_settings = settings
        app.state.refinement_service = RefinementService(
            settings, httpx.MockTransport(self._service)
        )
        app.state.github_app = GithubApp(APP, github)
        app.dependency_overrides[deps.get_current_user] = lambda: who
        app.dependency_overrides[deps.get_session] = lambda: self
        async with (
            github,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            return await client.get(asked)


@pytest.mark.parametrize(
    ("viewer", "pull", "state"),
    [
        (OWNER, {"state": "open", "merged": False}, "open"),
        (OWNER, {"state": "closed", "merged": False, "merged_at": None}, "closed"),
        (OWNER, MERGED, "merged"),
        (SHAREE, MERGED, "merged"),
        (STRANGER, MERGED, None),
    ],
    ids=["open", "closed", "merged", "sharee", "stranger"],
)
async def test_the_page_is_told_how_the_records_pull_request_stands(
    viewer: Principal, pull: dict[str, Any], state: str | None
) -> None:
    """Break: a merged pull request called closed, another one asked about, a database
    connection held while GitHub answers, or a stranger told anything."""
    world = World()
    world.pull = pull

    answer = await world.get(viewer)

    if state is None:
        assert (answer.status_code, world.asked_service, world.sent) == (404, [], [])
        return
    assert (answer.status_code, answer.json()) == (200, {"state": state})
    assert world.asked_service == [f"/v1/rounds/{ROUND}"]
    [read] = world.read_the_pull_request()
    assert read.url.path == "/repos/Acme/Widget/pulls/7"
    assert world.log[: world.log.index("github")].count("commit") == 2


@pytest.mark.parametrize(
    "record",
    [
        {"url": "https://evil.example/acme/widget/pull/7"},
        {"url": "https://github.com/acme/widget/issues/7"},
        {"url": "https://github.com/acme/widget/pull/7/../../../user"},
        {"url": "https://github.com/acme/other/pull/7"},
        {"url": None, "state": "failed"},
        {"url": None, "state": "not_published"},
        {"round": "run-fedcba9876543210"},
    ],
    ids=["host", "path", "climbing", "other-workflow", "failed", "kept", "other-round"],
)
async def test_only_a_pull_request_of_this_workflows_repository_is_asked_about(
    record: dict[str, Any],
) -> None:
    """Break: a stored string turned into a call to GitHub, or a repository that only
    another workflow's round worked on read for this one."""
    world = World()
    world.record.update(record)

    answer = await world.get()

    assert (answer.status_code, answer.json()) == (200, {"state": "unknown"})
    assert world.sent == []


TOKENS = "POST /app/installations/11/access_tokens"
PULL = "GET /repos/Acme/Widget/pulls/7"


@pytest.mark.parametrize(
    ("refused", "with_", "permission"),
    [
        (PULL, "<html>try later</html>", "write"),
        (PULL, "{}", "write"),
        (PULL, "[]", "write"),
        (TOKENS, 422, "write"),
        (PULL, 404, "write"),
        (PULL, 500, "write"),
        (PULL, httpx.ReadTimeout, "write"),
        ("GET /repositories/22", 404, "write"),
        (PULL, None, "none"),
    ],
    ids=[
        "not-json",
        "no-fields",
        "a-list",
        "not-approved",
        "gone",
        "down",
        "slow",
        "removed",
        "no-access",
    ],
)
async def test_github_saying_no_is_not_known_rather_than_an_error(
    refused: str, with_: int | str | type[Exception] | None, permission: str
) -> None:
    """Break: an outage or a removed App shown as an error, or as a closed one."""
    world = World()
    world.permission = permission
    if with_ is not None:
        world.refusals[refused] = with_

    answer = await world.get()

    assert (answer.status_code, answer.json()) == (200, {"state": "unknown"})


async def test_the_token_that_reads_it_can_read_pull_requests_and_nothing_else() -> (
    None
):
    """Break: the pull request read with a token that writes, or reads the files."""
    world = World()

    await world.get()

    [read] = world.read_the_pull_request()
    assert read.headers["authorization"] == "Bearer pull_requests=read"


@pytest.mark.parametrize(
    ("refused", "with_", "permission", "made"),
    [
        (PULL, None, "write", 2),
        (PULL, 500, "write", 2),
        (PULL, httpx.ReadTimeout, "write", 2),
        (TOKENS, 422, "write", 1),
        (PULL, None, "none", 1),
    ],
    ids=["answered", "down", "slow", "not-approved", "no-access"],
)
async def test_every_token_made_to_ask_is_ended_before_the_answer(
    refused: str,
    with_: int | type[Exception] | None,
    permission: str,
    made: int,
) -> None:
    """Break: a token of the owner's repository left alive for an hour."""
    world = World()
    world.permission = permission
    if with_ is not None:
        world.refusals[refused] = with_

    await world.get()

    assert len(world.made) == made
    assert sorted(world.ended) == sorted(world.made)


@pytest.mark.parametrize("connected", [True, False], ids=["connected", "disconnected"])
async def test_a_name_that_has_been_two_repositories_is_not_known(
    connected: bool,
) -> None:
    """Break: the pull request of the same number read in a newer repository that took
    an earlier one's name."""
    world = World()
    earlier = _source(21, "acme/widget")
    row = _round(WORKFLOW, earlier)
    row.created_at = datetime(2026, 12, 1, tzinfo=UTC)
    if connected:
        world.rows.append(earlier)
    else:
        row.source_id = None
    world.rows.append(row)

    answer = await world.get()

    assert (answer.status_code, answer.json()) == (200, {"state": "unknown"})
    assert world.sent == []


async def test_a_round_the_service_does_not_know_is_not_found() -> None:
    """Break: a mistyped or purged round reported as the service being down."""
    world = World()
    world._service = lambda request: httpx.Response(404, json={"error": "not_found"})

    answer = await world.get()

    assert (answer.status_code, answer.json()) == (404, {"detail": "Plan not found"})
    assert world.sent == []


async def test_an_id_no_round_could_have_is_not_found_and_not_sent_on() -> None:
    """Break: what a person typed in a page's address sent to the service as an id."""
    world = World()

    answer = await world.get(asked=ASKED.replace(ROUND, "Run%3Fowner=x"))

    assert (answer.status_code, answer.json()) == (404, {"detail": "Plan not found"})
    assert (world.asked_service, world.sent) == ([], [])
