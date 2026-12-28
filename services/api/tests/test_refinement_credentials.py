"""What a workflow's owner chooses its agents' sign-in or key from, and who else can see
or change it."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from credential_vault_support import ROSTER, stored_key
from fastapi import FastAPI
from selected_reads_support import passes, selected_rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql.dml import OnConflictDoUpdate

from ge_api import deps
from ge_api.db.tables import (
    RefinementCredentialChoice,
    TraceFolder,
    TraceFolderShare,
    UserCredential,
    UserPluginPick,
)
from ge_api.routers import refinement
from ge_api.services import credentials
from ge_core.models.agent_roster import ModelCatalogState, NativeAgentDefinition
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role

NOW = datetime.now(UTC)
WORKFLOW, OTHERS_WORKFLOW, EVAL = UUID(int=1), UUID(int=2), UUID(int=3)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
ANTHROPIC, OPENAI = CredentialProvider.ANTHROPIC, CredentialProvider.OPENAI
SIGN_IN = CredentialKind.OAUTH_SUBSCRIPTION
URL = f"/refinement/workflows/{WORKFLOW}/credentials"


AGENTS = (
    *ROSTER,
    NativeAgentDefinition(
        "antigravity-cli",
        CredentialProvider.ANTIGRAVITY,
        (CredentialKind.OAUTH_SUBSCRIPTION, CredentialKind.API_PROXY),
        ModelCatalogState.RUNTIME_DEFAULT,
    ),
)


class Store:
    """Stored rows the real statements read and write."""

    def __init__(self) -> None:
        """The owner's shared workflow, and one of a stranger's."""
        self.rows: list[Any] = [
            TraceFolder(folder_id=WORKFLOW, owner_id="owner", name="a", created_at=NOW),
            TraceFolder(
                folder_id=OTHERS_WORKFLOW, owner_id="stranger", name="a", created_at=NOW
            ),
            TraceFolderShare(folder_id=WORKFLOW, user_id=SHAREE.user_id),
        ]
        #: Each notice queued and each commit, in order.
        self.log: list[str] = []

    def choices(self) -> list[RefinementCredentialChoice]:
        """Each stored choice."""
        return [r for r in self.rows if isinstance(r, RefinementCredentialChoice)]

    async def get(self, entity: type, key: UUID) -> Any:
        """The credential with this id."""
        assert entity is UserCredential
        saved = (row for row in self.rows if isinstance(row, UserCredential))
        return next((row for row in saved if row.credential_id == key), None)

    async def scalar(self, statement: Any) -> Any:
        """The first value read."""
        found = selected_rows(statement, self.rows, now=NOW)
        return found[0][0] if found else None

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of every row read."""
        return [row[0] for row in selected_rows(statement, self.rows, now=NOW)]

    async def execute(self, statement: Any) -> None:
        """Delete the rows a statement matches, or store one over the row its conflict
        target finds, where an empty value equals another."""
        if isinstance(statement, sa.sql.Select):
            compiled = statement.compile(dialect=postgresql.dialect())
            assert "pg_notify" in str(compiled)
            (subjects,) = (v for v in compiled.params.values() if isinstance(v, list))
            self.log.append(f"notify {' '.join(subjects)}")
            return
        if isinstance(statement, sa.sql.dml.Delete):
            for row in self.choices():
                if passes(row, statement):
                    self.rows.remove(row)
            return
        values = {c.key: getattr(v, "value", NOW) for c, v in statement._values.items()}
        conflict = statement._post_values_clause
        assert isinstance(conflict, OnConflictDoUpdate)
        target = conflict.inferred_target_elements
        (index,) = (i for i in RefinementCredentialChoice.__table__.indexes if i.unique)
        assert set(target) == {column.name for column in index.columns}
        for row in self.choices():
            if all(getattr(row, name) == values[name] for name in target):
                for name, value in conflict.update_values_to_set:
                    setattr(row, name, NOW if name == "chosen_at" else value)
                return
        self.rows.append(RefinementCredentialChoice(**values))

    async def commit(self) -> None:
        """Every row is stored as it is written."""
        self.log.append("commit")


class Page:
    """The settings routes, as one person's browser calls them."""

    def __init__(self) -> None:
        """Refinement is on, and nothing is saved."""
        self.store, self.on = Store(), True
        self.services = SimpleNamespace(
            settings=SimpleNamespace(cheaperinference_byok_enabled=False),
            gateway_route_lifecycle=object(),
        )

    def save(
        self,
        label: str,
        provider: CredentialProvider = ANTHROPIC,
        kind: CredentialKind = SIGN_IN,
        **row: Any,
    ) -> UserCredential:
        """Save a credential, the owner's unless told otherwise."""
        saved = stored_key(provider, kind, secret_ref="made-up", label=label, **row)
        self.store.rows.append(saved)
        return saved

    async def call(
        self, method: str, url: str, who: Principal = OWNER, **sent: Any
    ) -> httpx.Response:
        """One request of *who*."""
        app = FastAPI()
        app.include_router(refinement.router)
        app.include_router(refinement.app_owned_router)
        app.dependency_overrides |= {
            deps.get_current_user: lambda: who,
            deps.get_session: lambda: self.store,
            deps.get_services: lambda: self.services,
        }
        if self.on:
            app.dependency_overrides[deps.require_refinement] = lambda: None
        else:
            app.state.api_settings = deps.ApiSettings(_env_file=None)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(method, url, **sent)

    async def read(self, lane: str = "", who: Principal = OWNER) -> httpx.Response:
        """What the settings page of the workflow, or of *lane*, reads."""
        return await self.call("GET", URL, who, params={"lane": lane})

    async def choose(
        self,
        credential: UserCredential | UUID | None,
        *,
        who: Principal = OWNER,
        role: str = "planner",
        **changed: Any,
    ) -> httpx.Response:
        """Save *credential* for one role, or clear it."""
        chosen = getattr(credential, "credential_id", credential)
        body = {
            "lane": "",
            "cli": "claude-code",
            "credential_id": chosen and str(chosen),
        }
        return await self.call("PUT", f"{URL}/{role}", who, json=body | changed)


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch) -> Page:
    """The routes, with the agent roster answered here since Harbor's own is slow."""
    monkeypatch.setattr(credentials, "native_agent_definitions", lambda: AGENTS)
    return Page()


def _saved(answer: httpx.Response) -> list[tuple[str, str, str, str | None]]:
    """The choices an answer lists: whose they are, and why one cannot run."""
    assert answer.status_code == 200, answer.text
    return [
        (
            one["lane"],
            one["role"],
            (one["credential"] or {}).get("label"),
            one["problem"],
        )
        for one in answer.json()["choices"]
    ]


def _cli(answer: httpx.Response, name: str) -> dict[str, Any]:
    """What an answer says of one CLI."""
    (found,) = (cli for cli in answer.json()["clis"] if cli["cli"] == name)
    return found


async def test_a_choice_is_kept_for_the_workflow_and_for_a_lane(page: Page) -> None:
    """Each is saved by itself and replaced by the next one; a lane's page also shows
    the workflow's, and no other lane's."""
    work, own = page.save("Work"), page.save("Personal")
    assert _saved(await page.choose(work)) == [("", "planner", "Work", None)]
    await page.choose(own, lane="a")
    await page.choose(own, lane="b")
    await page.choose(work, role="builder")
    assert _saved(await page.choose(work, lane="a")) == [
        ("", "builder", "Work", None),
        ("", "planner", "Work", None),
        ("a", "planner", "Work", None),
    ]
    assert len(page.store.choices()) == 4


async def test_clearing_a_choice_leaves_no_row_behind(page: Page) -> None:
    """A row with nothing in it would read as removed. Only the one asked for goes: not
    the workflow's, another role's or CLI's, nor an eval's."""
    work = page.save("Work")
    await page.choose(work)
    await page.choose(work, lane="a")
    await page.choose(work, lane="a", role="builder")
    codex = page.save("Codex", OPENAI)
    await page.choose(codex, lane="a", cli="codex")
    page.store.rows.append(
        RefinementCredentialChoice(
            workflow_id=WORKFLOW,
            lane="",
            eval_id=EVAL,
            role="planner",
            cli="claude-code",
            credential_id=work.credential_id,
        )
    )
    answer = await page.choose(None, lane="a")
    assert _saved(answer) == [
        ("", "planner", "Work", None),
        ("a", "builder", "Work", None),
        ("a", "planner", "Codex", None),
    ]
    await page.choose(None)
    assert [row.eval_id for row in page.store.choices()] == [None, None, EVAL]
    assert (await page.choose(None)).status_code == 200


async def test_a_saved_or_cleared_choice_is_announced_as_it_commits(page: Page) -> None:
    """The owner's other tabs read the choice again; a refused save says nothing."""
    cards = " ".join(
        f"__live_refinement_cards__:{json.dumps([viewer.user_id, str(WORKFLOW)])}"
        for viewer in (OWNER, SHAREE)
    )
    saved = [f"notify refinement:{WORKFLOW} {cards}", "commit"]
    work = page.save("Work")
    assert (await page.choose(work)).status_code == 200
    assert page.store.log == saved
    assert (await page.choose(None)).status_code == 200
    assert page.store.log == saved * 2
    codex = page.save("Codex", OPENAI)
    assert (await page.choose(codex)).status_code == 409
    assert (await page.choose(work, who=STRANGER)).status_code == 404
    assert page.store.log == saved * 2


@pytest.mark.parametrize("who", [SHAREE, STRANGER, ADMIN], ids=lambda who: who.user_id)
async def test_only_the_owner_reads_or_changes_a_choice(
    page: Page, who: Principal
) -> None:
    """Whoever else may open the workflow gets the answer of one that is not there."""
    work = page.save("Work")
    await page.choose(work)
    theirs = page.save("Theirs", user_id=who.user_id)
    for answer in (
        await page.read(who=who),
        await page.choose(theirs, who=who),
        await page.choose(work, who=who),
        await page.choose(None, who=who),
    ):
        assert (answer.status_code, answer.json()) == (
            404,
            {"detail": "Workflow not found"},
        )
    assert _saved(await page.read()) == [("", "planner", "Work", None)]


async def test_what_no_job_could_run_on_is_not_saved(page: Page) -> None:
    """Else every job would be refused later. Another person's reads the same as one
    that does not exist, so nobody learns which ids are real."""
    refused = [
        page.save("Another's", user_id="stranger"),
        UUID(int=404),
        page.save("Removed", revoked_at=NOW),
        page.save(
            "Expired", kind=CredentialKind.API_KEY, expires_at=NOW - timedelta(1)
        ),
        page.save("For codex", OPENAI),
        page.save(
            "Another provider's", CredentialProvider.OPENROUTER, CredentialKind.API_KEY
        ),
    ]
    answers = [await page.choose(credential) for credential in refused]
    assert {answer.status_code for answer in answers} == {409}
    assert len({answer.text for answer in answers}) == 1
    assert answers[0].json()["detail"]["code"] == "choice_not_offered"
    assert page.store.choices() == []


async def test_a_removed_choice_stays_with_its_reason(page: Page) -> None:
    """The page says which one was removed, instead of showing the default."""
    page.save("Default", is_default=True)
    chosen = page.save("Work")
    await page.choose(chosen)
    chosen.revoked_at = NOW
    answer = await page.read()
    assert _saved(answer) == [("", "planner", "Work", "choice_removed")]
    offered = _cli(answer, "claude-code")["credentials"]
    assert [one["label"] for one in offered] == ["Default"]


@pytest.mark.parametrize("left", ["nothing", "another person's"])
async def test_a_choice_that_is_no_longer_the_owners_shows_no_name(
    page: Page, left: str
) -> None:
    """Its row was deleted, or belongs to someone else, whose name for it is theirs."""
    chosen = page.save("Work")
    await page.choose(chosen)
    if left == "nothing":
        page.store.rows.remove(chosen)
        page.store.choices()[0].credential_id = None
    else:
        chosen.user_id = "stranger"
    answer = await page.read()
    assert _saved(answer) == [("", "planner", None, "choice_removed")]
    assert "Work" not in answer.text


async def test_the_page_says_what_runs_when_nothing_is_chosen(page: Page) -> None:
    """The only one, none of two, then the default; and why a job would be refused."""

    async def default(cli: str = "claude-code") -> tuple[str | None, str | None]:
        """What a job takes, or why it takes none."""
        found = _cli(await page.read(), cli)
        return found["default_id"], found["default_problem"]

    assert await default() == (None, "no_credential")
    first = page.save("First")
    assert await default() == (str(first.credential_id), None)
    second = page.save("Second", kind=CredentialKind.API_KEY)
    assert await default() == (None, "credential_ambiguous")
    second.is_default = True
    assert await default() == (str(second.credential_id), None)
    offered = _cli(await page.read(), "claude-code")["credentials"]
    assert {(one["label"], one["kind"]) for one in offered} == {
        ("First", "oauth_subscription"),
        ("Second", "api_key"),
    }
    assert await default("codex") == (None, "no_credential")


async def test_the_page_names_what_is_picked_under_plugins(page: Page) -> None:
    """The planner and the builder take the refinement's pick. An eval's builder and
    solver take the eval creator's before it, and a judge without one has none."""
    work, key = page.save("Work"), page.save("Key", OPENAI, CredentialKind.API_KEY)
    gone = page.save("Gone", revoked_at=NOW)
    for plugin, role, cli, credential in (
        ("workflow-refinement", "agent", "codex", key),
        ("eval-creator", "builder", "claude-code", work),
        ("eval-creator", "review", "claude-code", gone),
    ):
        page.store.rows.append(
            UserPluginPick(
                user_id="owner",
                plugin=plugin,
                role=role,
                agent=cli,
                model=f"{cli}-model",
                credential_id=credential.credential_id,
                agent_options={"reasoning_effort": "high"},
            )
        )

    picks = (await page.read()).json()["picks"]

    assert [
        (
            each["plugin"],
            each["role"],
            each["agent"]["cli"],
            each["credential"]["label"],
        )
        for each in picks
    ] == [
        ("workflow-refinement", "planner", "codex", "Key"),
        ("workflow-refinement", "builder", "codex", "Key"),
        ("eval-creator", "builder", "claude-code", "Work"),
        ("eval-creator", "builder", "codex", "Key"),
        ("eval-creator", "solver", "claude-code", "Work"),
        ("eval-creator", "solver", "codex", "Key"),
        ("eval-creator", "review", "claude-code", "Gone"),
    ]
    assert picks[0]["agent"] == {
        "cli": "codex",
        "model": "codex-model",
        "effort": "high",
    }
    assert [each["problem"] for each in picks] == [None] * 6 + ["choice_removed"]


async def test_a_cli_the_app_cannot_place_does_not_break_the_page(
    page: Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its own line says so, and the others can still be set."""
    broken = [
        replace(row, error="import failed") if row.name == "codex" else row
        for row in ROSTER
    ]
    monkeypatch.setattr(credentials, "native_agent_definitions", lambda: broken)
    work = page.save("Work")
    answer = await page.choose(work)
    assert _saved(answer) == [("", "planner", "Work", None)]
    assert _cli(answer, "codex")["default_problem"] == "credential_unusable"


async def test_a_lane_is_named_as_a_run_names_it(page: Page) -> None:
    """The run routes take 255 bytes, so one more is no lane a job can have, and a much
    longer one fails in the index of the saved choices."""
    work, longest = page.save("Work"), "é" * 127 + "a"
    assert _saved(await page.choose(work, lane=longest)) == [
        (longest, "planner", "Work", None)
    ]
    assert _saved(await page.read(longest)) == [(longest, "planner", "Work", None)]
    for refused in (
        await page.choose(work, lane=longest + "a"),
        await page.read(longest + "a"),
    ):
        assert refused.status_code == 422
        (error,) = refused.json()["detail"]
        assert error["msg"] == "Value error, must be at most 255 bytes"
    assert len(page.store.choices()) == 1


async def test_what_the_routes_do_not_take(page: Page) -> None:
    """A role without a setting, text Postgres cannot store, and a forgotten lane, which
    would change the whole workflow's."""
    work = page.save("Work")
    assert (await page.choose(work, role="judge")).status_code == 422
    assert (await page.choose(work, lane="a\x00")).status_code == 422
    assert (await page.read("a\x00")).status_code == 422
    body = {"cli": "claude-code", "credential_id": str(work.credential_id)}
    forgot = await page.call("PUT", f"{URL}/planner", json=body)
    assert forgot.status_code == 422
    assert page.store.choices() == []


async def test_a_choice_is_made_before_refinement_is_on(page: Page) -> None:
    """The app keeps it, so it needs no service; still nobody but the owner sees it."""
    page.on = False
    work = page.save("Work")
    assert _saved(await page.choose(work, lane="a")) == [("a", "planner", "Work", None)]
    assert _saved(await page.read("a")) == [("a", "planner", "Work", None)]
    assert (await page.read("a", SHAREE)).status_code == 404
    assert (await page.choose(work, who=SHAREE)).status_code == 404
    assert len(page.store.choices()) == 1


async def test_choosing_credential_for_deleting_lane_returns_409(page: Page) -> None:
    """Open lane removal blocks lane credential writes with 409 lane_deleting."""
    from ge_api.db.tables import DataRemoval
    from ge_api.services.data_removals import LANE_DELETING

    work = page.save("Work")
    page.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=97),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )
    blocked = await page.choose(work, lane="mac")
    assert blocked.status_code == 409
    assert blocked.json() == {
        "detail": {"code": "lane_deleting", "message": LANE_DELETING}
    }
    assert (await page.choose(work, lane="")).status_code == 200


@pytest.mark.parametrize(
    ("cli", "provider"),
    [
        ("claude-code", CredentialProvider.DEEPSEEK),
        ("claude-code", OPENAI),
        ("claude-code", CredentialProvider.OPENROUTER),
        ("codex", ANTHROPIC),
        ("codex", CredentialProvider.OPENROUTER),
    ],
)
async def test_explicit_gateway_key(
    page: Page, cli: str, provider: CredentialProvider
) -> None:
    """A routable key is offered by provider but never becomes the CLI default."""
    page.services.settings.cheaperinference_byok_enabled = True
    key = page.save("Work", provider, CredentialKind.API_KEY, is_default=True)
    page.save("Foreign", provider, CredentialKind.API_KEY, user_id="stranger")
    page.save(
        "Expired", provider, CredentialKind.API_KEY, expires_at=NOW - timedelta(1)
    )
    page.save("Removed", provider, CredentialKind.API_KEY, revoked_at=NOW)
    page.save("Unroutable", CredentialProvider.GOOGLE, CredentialKind.API_KEY)
    offered = _cli(await page.read(), cli)
    assert [row["credential_id"] for row in offered["credentials"]] == [
        str(key.credential_id)
    ]
    assert (offered["default_id"], offered["default_problem"]) == (
        None,
        "no_credential",
    )
    answer = await page.choose(key, cli=cli, lane="dev")
    assert _saved(answer) == [("dev", "planner", "Work", None)]
    assert _cli(answer, cli)["credentials"][0]["provider"] == provider.value
    assert answer.json()["choices"][0]["credential"]["provider"] == provider.value
    page.services.gateway_route_lifecycle = None
    assert _cli(await page.read(), cli)["credentials"] == []
    assert (await page.choose(key, cli=cli)).status_code == 409


async def test_gateway_preserves_antigravity_choices(page: Page) -> None:
    """Antigravity offers its own sign-in and proxy even with other keys available."""
    page.services.settings.cheaperinference_byok_enabled = True
    cli = "antigravity-cli"
    page.save("Login", CredentialProvider.ANTIGRAVITY)
    page.save("Proxy", CredentialProvider.ANTIGRAVITY, CredentialKind.API_PROXY)
    page.save("Other proxy", OPENAI, CredentialKind.API_PROXY)
    key = page.save("Other", OPENAI, CredentialKind.API_KEY)
    offered = _cli(await page.read(), cli)["credentials"]
    assert sorted(row["label"] for row in offered) == ["Login", "Proxy"]
    assert (await page.choose(key, cli=cli)).status_code == 409


@pytest.mark.parametrize("disabled", ["flag", "lifecycle"])
async def test_saved_gateway_choice_tracks_availability(
    page: Page, disabled: str
) -> None:
    """A disabled gateway marks both the override and the plugin pick unusable."""
    page.services.settings.cheaperinference_byok_enabled = True
    key = page.save("Other", OPENAI, CredentialKind.API_KEY)
    page.store.rows.append(
        UserPluginPick(
            user_id="owner",
            plugin="workflow-refinement",
            role="agent",
            agent="claude-code",
            model="openai/gpt-6-luna",
            credential_id=key.credential_id,
            agent_options={},
        )
    )
    assert (await page.choose(key)).status_code == 200
    if disabled == "flag":
        page.services.settings.cheaperinference_byok_enabled = False
    else:
        page.services.gateway_route_lifecycle = None
    for expected in ("choice_unusable", None, "choice_removed"):
        answer = (await page.read()).json()
        assert answer["choices"][0]["problem"] == expected
        assert answer["picks"][0]["problem"] == expected
        assert answer["picks"][0]["credential"]["provider"] == "openai"
        if expected == "choice_unusable":
            page.services.settings.cheaperinference_byok_enabled = True
            page.services.gateway_route_lifecycle = object()
        elif expected is None:
            key.revoked_at = NOW
            page.services.gateway_route_lifecycle = None
