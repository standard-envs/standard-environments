"""How a job, a retry, a gateway route and a task's secrets resolve their saved keys,
against stored rows answered by each read's own filter (STA-272 K1)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from credential_vault_support import NOW, Vault, stored_key, use_roster

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    TaskSecretMissing,
    list_credentials,
    reresolve_for_retry,
    resolve_for_run,
    resolve_gateway_api_key,
    resolve_job_credentials,
    resolve_task_secrets,
    select_credentials_for_job,
)
from ge_api.services.last_used import LAST_USED_WINDOW
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole

ANTHROPIC = CredentialProvider.ANTHROPIC
OPENAI = CredentialProvider.OPENAI
GOOGLE = CredentialProvider.GOOGLE
DEEPSEEK = CredentialProvider.DEEPSEEK
HUGGINGFACE = CredentialProvider.HUGGINGFACE
XAI = CredentialProvider.XAI
OAUTH = CredentialKind.OAUTH_SUBSCRIPTION
API_KEY = CredentialKind.API_KEY
AGENT = CredentialRole.AGENT
JUDGE = CredentialRole.JUDGE


@pytest.fixture(autouse=True)
def _roster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test reads the pinned roster's rows instead of Harbor's discovery."""
    use_roster(monkeypatch)


@pytest.fixture
def store(tmp_path: Path) -> LocalFileSecretStore:
    """The local vault backend, empty."""
    return LocalFileSecretStore(tmp_path / "vault")


async def saved(
    store: LocalFileSecretStore,
    provider: CredentialProvider = OPENAI,
    kind: CredentialKind = API_KEY,
    secret: str | None = None,
    **values: Any,
) -> UserCredential:
    """A saved key whose made-up secret *store* holds."""
    ref = await store.put(secret or f"made-up-{uuid4().hex}")
    return stored_key(provider, kind, secret_ref=ref, **values)


def unissued() -> str:
    """A reference in the vault's own form that holds no secret."""
    return f"file:{uuid4().hex}"


def ids(selected: dict[CredentialRole, UserCredential]) -> dict[CredentialRole, UUID]:
    """Each selected role's credential id."""
    return {role: row.credential_id for role, row in selected.items()}


@pytest.mark.anyio
async def test_a_retry_keeps_each_original_binding_over_a_default(
    store: LocalFileSecretStore,
) -> None:
    """A runnable original stays bound even when a default of its kind exists."""
    agent = await saved(store, ANTHROPIC, OAUTH)
    judge = await saved(store, OPENAI, API_KEY)
    default = await saved(store, ANTHROPIC, OAUTH, is_default=True)
    bindings = [(AGENT, agent.credential_id), (JUDGE, judge.credential_id)]

    kept = await reresolve_for_retry(
        Vault(agent, judge, default).session, user_id="owner", bindings=bindings
    )

    assert kept == [(AGENT, agent.credential_id), (JUDGE, judge.credential_id)]


@pytest.mark.anyio
async def test_a_retry_refuses_an_unusable_original_instead_of_replacing_it(
    store: LocalFileSecretStore,
) -> None:
    """A revoked original names its role and health; the live default is not used."""
    agent = await saved(store, ANTHROPIC, OAUTH)
    judge = await saved(store, OPENAI, API_KEY, revoked_at=NOW)
    default = await saved(store, OPENAI, API_KEY, is_default=True)
    vault = Vault(agent, judge, default)

    with pytest.raises(
        CredentialUnusable, match="^judge credential is revoked; retry requires"
    ):
        await reresolve_for_retry(
            vault.session,
            user_id="owner",
            bindings=[(AGENT, agent.credential_id), (JUDGE, judge.credential_id)],
        )


@pytest.mark.anyio
async def test_a_retry_refuses_a_binding_another_user_owns(
    store: LocalFileSecretStore,
) -> None:
    """The original is read as the retrying owner's, so someone else's is refused."""
    theirs = await saved(store, user_id="someone-else")

    with pytest.raises(CredentialForbidden):
        await reresolve_for_retry(
            Vault(theirs).session,
            user_id="owner",
            bindings=[(AGENT, theirs.credential_id)],
        )


@pytest.mark.anyio
async def test_named_keys_take_their_roles_where_selection_would_be_ambiguous(
    store: LocalFileSecretStore,
) -> None:
    """A named agent key wins over two keys that could each run the agent."""
    named = await saved(store, ANTHROPIC, OAUTH)
    rival = await saved(store, ANTHROPIC, API_KEY)
    judge = await saved(store, OPENAI, API_KEY)

    selected = await select_credentials_for_job(
        Vault(named, rival, judge).session,
        user_id="owner",
        agents=["claude-code", "oracle"],
        agent_credential_id=named.credential_id,
        judge_credential_id=judge.credential_id,
    )

    assert ids(selected) == {AGENT: named.credential_id, JUDGE: judge.credential_id}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("agents", "refusal"),
    [
        (
            ["claude-code", "codex"],
            "cannot run codex: the pinned Harbor agent requires openai api_key or "
            "oauth_subscription",
        ),
        (["oracle", "aider"], "^credential mapping unavailable for agent aider$"),
    ],
)
async def test_a_named_agent_key_must_fit_every_agent_that_spends(
    store: LocalFileSecretStore, agents: list[str], refusal: str
) -> None:
    """Each spending agent is checked: one that wants another provider, or that the
    roster cannot place, refuses the named key."""
    named = await saved(store, ANTHROPIC, OAUTH)

    with pytest.raises(CredentialUnusable, match=refusal):
        await select_credentials_for_job(
            Vault(named).session,
            user_id="owner",
            agents=agents,
            agent_credential_id=named.credential_id,
        )


@pytest.mark.anyio
async def test_spendless_agents_take_any_named_key(
    store: LocalFileSecretStore,
) -> None:
    """Agents that spend nothing need no provider match, so any named key is taken."""
    named = await saved(store, GOOGLE, API_KEY)

    selected = await select_credentials_for_job(
        Vault(named).session,
        user_id="owner",
        agents=["oracle", "nop"],
        agent_credential_id=named.credential_id,
    )

    assert ids(selected) == {AGENT: named.credential_id}


@pytest.mark.anyio
async def test_a_judge_only_call_selects_no_agent_key(
    store: LocalFileSecretStore,
) -> None:
    """With no agents the only role filled is the named judge, live keys or not."""
    judge = await saved(store, OPENAI, API_KEY)
    spare = await saved(store, OPENAI, API_KEY, is_default=True)
    vault = Vault(judge, spare)

    named = await select_credentials_for_job(
        vault.session,
        user_id="owner",
        agents=[],
        judge_credential_id=judge.credential_id,
    )
    unnamed = await select_credentials_for_job(
        vault.session, user_id="owner", agents=[]
    )

    assert (ids(named), unnamed) == ({JUDGE: judge.credential_id}, {})


@pytest.mark.anyio
async def test_the_keys_selection_reads_are_the_owners_live_ones_newest_first() -> None:
    """The read behind every selection skips revoked keys and orders by `created_at`,
    whatever order the rows were stored in."""
    old, new, middle, revoked = (
        stored_key(secret_ref=unissued(), label=label, created_at=created, **values)
        for label, created, values in (
            ("old", NOW - timedelta(days=2), {}),
            ("new", NOW, {}),
            ("middle", NOW - timedelta(days=1), {}),
            ("revoked", NOW - timedelta(hours=1), {"revoked_at": NOW}),
        )
    )

    listed = await list_credentials(
        Vault(old, new, middle, revoked).session, user_id="owner"
    )

    assert [row.label for row in listed] == ["new", "middle", "old"]


@pytest.mark.anyio
async def test_selection_reads_only_the_owners_live_keys(
    store: LocalFileSecretStore,
) -> None:
    """Another user's key and the owner's revoked one are never candidates."""
    theirs = await saved(store, ANTHROPIC, OAUTH, user_id="someone-else")
    revoked = await saved(store, ANTHROPIC, API_KEY, revoked_at=NOW)
    live = await saved(store, ANTHROPIC, OAUTH)

    without = await select_credentials_for_job(
        Vault(theirs, revoked).session, user_id="owner", agents=["claude-code"]
    )
    with_live = await select_credentials_for_job(
        Vault(theirs, revoked, live).session, user_id="owner", agents=["claude-code"]
    )

    assert (without, ids(with_live)) == ({}, {AGENT: live.credential_id})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("agents", "error", "refusal"),
    [
        (
            ["claude-code", "aider", "aider"],
            CredentialUnusable,
            "^credential mapping unavailable for agents: aider$",
        ),
        (
            ["codex", "claude-code"],
            CredentialSelectionAmbiguous,
            r"needing more than one provider \(anthropic, openai\)",
        ),
        (["broken"], CredentialUnusable, "^credential mapping unavailable for agent"),
    ],
)
async def test_selection_refuses_agents_it_cannot_fund_from_one_provider(
    store: LocalFileSecretStore,
    agents: list[str],
    error: type[Exception],
    refusal: str,
) -> None:
    """Agents the roster cannot place beside ones it can, two providers, or a failed
    discovery are refused rather than guessed."""
    live = await saved(store, ANTHROPIC, OAUTH)

    with pytest.raises(error, match=refusal):
        await select_credentials_for_job(
            Vault(live).session, user_id="owner", agents=agents
        )


@pytest.mark.anyio
async def test_the_judges_key_is_no_agent_candidate(
    store: LocalFileSecretStore,
) -> None:
    """A same-provider judge key leaves one agent candidate, not an ambiguity."""
    judge = await saved(store, ANTHROPIC, API_KEY)
    agent = await saved(store, ANTHROPIC, OAUTH)

    selected = await select_credentials_for_job(
        Vault(judge, agent).session,
        user_id="owner",
        agents=["claude-code"],
        judge_credential_id=judge.credential_id,
    )

    assert ids(selected) == {JUDGE: judge.credential_id, AGENT: agent.credential_id}


@pytest.mark.anyio
async def test_several_fitting_keys_need_one_default(
    store: LocalFileSecretStore,
) -> None:
    """Two fitting keys are refused by name until one is the default, then used."""
    first = await saved(store, OPENAI, OAUTH, label="work")
    second = await saved(store, OPENAI, API_KEY, label="home")
    other = await saved(store, ANTHROPIC, OAUTH)
    vault = Vault(first, second, other)

    with pytest.raises(
        CredentialSelectionAmbiguous, match=r"could run this job \('home', 'work'\)"
    ):
        await select_credentials_for_job(
            vault.session, user_id="owner", agents=["codex"]
        )
    vault.stored[second.credential_id]["is_default"] = True
    vault.loaded.clear()
    selected = await select_credentials_for_job(
        vault.session, user_id="owner", agents=["codex"]
    )

    assert ids(selected) == {AGENT: second.credential_id}


@pytest.mark.anyio
async def test_spendless_agents_take_the_one_key_that_starts_no_machines(
    store: LocalFileSecretStore,
) -> None:
    """A compute key funds no agent, so the spendless fallback skips it."""
    compute = await saved(store, HUGGINGFACE, API_KEY)
    key = await saved(store, GOOGLE, API_KEY)

    alone = await select_credentials_for_job(
        Vault(compute).session, user_id="owner", agents=["oracle"]
    )
    beside = await select_credentials_for_job(
        Vault(compute, key).session, user_id="owner", agents=["oracle"]
    )

    assert (alone, ids(beside)) == ({}, {AGENT: key.credential_id})


@pytest.mark.anyio
@pytest.mark.parametrize("agents", [["aider"], ["gemini-cli"]])
async def test_no_fitting_key_selects_nothing(
    store: LocalFileSecretStore, agents: list[str]
) -> None:
    """An agent the roster cannot place, or one whose provider has no live key here,
    leaves the agent role empty."""
    live = await saved(store, ANTHROPIC, OAUTH)

    selected = await select_credentials_for_job(
        Vault(live).session, user_id="owner", agents=agents
    )

    assert selected == {}


@pytest.mark.anyio
async def test_each_role_resolves_to_its_own_environment(
    store: LocalFileSecretStore,
) -> None:
    """The agent's sign-in and the judge's key stay in separate role environments."""
    agent = await saved(store, ANTHROPIC, OAUTH, secret="made-up-agent-sign-in")
    judge = await saved(store, OPENAI, API_KEY, secret="made-up-judge-key")
    vault = Vault(agent, judge)

    resolved = await resolve_job_credentials(
        vault.session,
        store,
        bindings={AGENT: agent.credential_id, JUDGE: judge.credential_id},
        user_id="owner",
        now=NOW,
    )

    assert {role: material.env for role, material in resolved.items()} == {
        AGENT: {"CLAUDE_CODE_OAUTH_TOKEN": "made-up-agent-sign-in"},
        JUDGE: {"OPENAI_API_KEY": "made-up-judge-key"},
    }
    assert [
        vault.stored[row.credential_id]["last_used_at"] for row in (agent, judge)
    ] == [
        NOW,
        NOW,
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("last_used", "stamped"),
    [
        (None, NOW),
        (NOW - timedelta(minutes=1), NOW - timedelta(minutes=1)),
        (NOW - LAST_USED_WINDOW - timedelta(seconds=1), NOW),
    ],
)
async def test_a_run_stamps_its_key_once_a_window(
    store: LocalFileSecretStore, last_used: object, stamped: object
) -> None:
    """The stamp writes a missing or stale `last_used_at` and leaves a recent one."""
    key = await saved(store, secret="made-up-run-key", last_used_at=last_used)
    other = await saved(store)
    vault = Vault(key, other)

    material = await resolve_for_run(
        vault.session, store, credential_id=key.credential_id, user_id="owner", now=NOW
    )

    assert material.env == {"OPENAI_API_KEY": "made-up-run-key"}
    assert vault.stored[key.credential_id]["last_used_at"] == stamped
    assert vault.loaded[key.credential_id].last_used_at == stamped
    assert vault.stored[other.credential_id]["last_used_at"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "kind", "values", "refusal"),
    [
        (OPENAI, API_KEY, {"revoked_at": NOW}, "was revoked at"),
        (
            ANTHROPIC,
            OAUTH,
            {"expires_at": NOW - timedelta(days=1)},
            "expired at .*; re-register it",
        ),
        (OPENAI, OAUTH, {"expires_at": NOW}, "is expired$"),
        (DEEPSEEK, API_KEY, {}, "no verified credential mapping for deepseek/api_key"),
        (
            XAI,
            OAUTH,
            {"expires_at": NOW + timedelta(days=1)},
            "holds unreadable material; re-register it$",
        ),
    ],
)
async def test_a_run_refuses_a_key_it_cannot_use_and_stamps_nothing(
    store: LocalFileSecretStore,
    provider: CredentialProvider,
    kind: CredentialKind,
    values: dict[str, Any],
    refusal: str,
) -> None:
    """Revoked, expired and unmaterialisable keys are refused by name, unstamped."""
    key = await saved(store, provider, kind, secret="made-up-unusable", **values)
    vault = Vault(key)

    with pytest.raises(CredentialUnusable, match=refusal):
        await resolve_for_run(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            now=NOW,
        )

    assert vault.stored[key.credential_id]["last_used_at"] is None


@pytest.mark.anyio
async def test_a_run_follows_up_to_three_replacements_of_its_key(
    store: LocalFileSecretStore,
) -> None:
    """Edits that commit while the launch reads land one per reread; the third ref,
    which holds a secret, is the one used."""
    key = stored_key(secret_ref=unissued())
    final = await store.put("made-up-third-replacement")
    vault = Vault(key)
    vault.edits = [
        (key.credential_id, {"secret_ref": unissued()}),
        (key.credential_id, {"secret_ref": unissued()}),
        (key.credential_id, {"secret_ref": final}),
    ]

    material = await resolve_for_run(
        vault.session, store, credential_id=key.credential_id, user_id="owner", now=NOW
    )

    assert material.env == {"OPENAI_API_KEY": "made-up-third-replacement"}
    assert vault.loaded[key.credential_id].secret_ref == final


@pytest.mark.anyio
async def test_a_run_stops_following_after_three_replacements(
    store: LocalFileSecretStore,
) -> None:
    """A fourth replacement is not waited for: the run is refused, its key unstamped."""
    key = stored_key(secret_ref=unissued())
    vault = Vault(key)
    vault.edits = [(key.credential_id, {"secret_ref": unissued()}) for _ in range(3)]
    vault.edits.append(
        (key.credential_id, {"secret_ref": await store.put("made-up-too-late")})
    )

    with pytest.raises(
        CredentialUnusable, match="has no material behind its reference"
    ):
        await resolve_for_run(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            now=NOW,
        )

    assert len(vault.edits) == 1
    assert vault.stored[key.credential_id]["last_used_at"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("edit", "refusal"),
    [
        ({}, "has no material behind its reference; re-register it$"),
        ({"secret_ref": unissued(), "revoked_at": NOW}, "was revoked at"),
    ],
)
async def test_a_run_refuses_a_missing_secret_the_row_does_not_replace(
    store: LocalFileSecretStore, edit: dict[str, object], refusal: str
) -> None:
    """A ref that holds still has nothing to follow, and a replacement that revoked the
    key is refused as a later launch would be."""
    key = stored_key(secret_ref=unissued())
    vault = Vault(key)
    vault.edits = [(key.credential_id, edit)]

    with pytest.raises(CredentialUnusable, match=refusal):
        await resolve_for_run(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            now=NOW,
        )


@pytest.mark.anyio
async def test_a_gateway_key_is_read_locked_and_stamped(
    store: LocalFileSecretStore,
) -> None:
    """The admitted key comes back secret-wrapped, from a row read FOR UPDATE."""
    key = await saved(store, DEEPSEEK, API_KEY, secret="made-up-gateway-key")
    vault = Vault(key)

    secret = await resolve_gateway_api_key(
        vault.session,
        store,
        credential_id=key.credential_id,
        user_id="owner",
        admitted_secret_ref=key.secret_ref,
        now=NOW,
    )

    assert secret.get_secret_value() == "made-up-gateway-key"
    assert vault.locked == [key.credential_id]
    assert vault.stored[key.credential_id]["last_used_at"] == NOW


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "kind", "values", "admitted", "refusal"),
    [
        (DEEPSEEK, API_KEY, {}, unissued(), "replaced after this run was admitted"),
        (GOOGLE, API_KEY, {}, None, "^gateway credential is not runnable$"),
        (OPENAI, OAUTH, {}, None, "^gateway credential is not runnable$"),
        (OPENAI, API_KEY, {"revoked_at": NOW}, None, "is not runnable$"),
    ],
    ids=["replaced-key", "no-own-key-route", "sign-in", "revoked-key"],
)
async def test_a_gateway_refuses_a_key_it_cannot_route(
    store: LocalFileSecretStore,
    provider: CredentialProvider,
    kind: CredentialKind,
    values: dict[str, Any],
    admitted: str | None,
    refusal: str,
) -> None:
    """A replaced key, a provider with no own-key route, a sign-in and a revoked key
    are refused and leave the row unstamped."""
    key = await saved(store, provider, kind, **values)
    vault = Vault(key)

    with pytest.raises(CredentialUnusable, match=refusal):
        await resolve_gateway_api_key(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            admitted_secret_ref=admitted,
            now=NOW,
        )

    assert vault.stored[key.credential_id]["last_used_at"] is None


@pytest.mark.anyio
async def test_a_gateway_key_without_material_is_refused(
    store: LocalFileSecretStore,
) -> None:
    """A row whose secret is gone names that, not a runnable key."""
    key = stored_key(DEEPSEEK, API_KEY, secret_ref=unissued())

    with pytest.raises(CredentialUnusable, match="material is unavailable"):
        await resolve_gateway_api_key(
            Vault(key).session, store, credential_id=key.credential_id, user_id="owner"
        )


@pytest.mark.anyio
async def test_a_task_secret_takes_the_default_live_key(
    store: LocalFileSecretStore,
) -> None:
    """A name no registry row fills is skipped; HF_TOKEN takes the default live key
    among the owner's, and the key used is stamped and returned."""
    default = await saved(store, HUGGINGFACE, API_KEY, "made-up-hf", is_default=True)
    spare = await saved(store, HUGGINGFACE, API_KEY)
    revoked = await saved(store, HUGGINGFACE, API_KEY, revoked_at=NOW)
    vault = Vault(default, spare, revoked)

    values, used = await resolve_task_secrets(
        vault.session, store, user_id="owner", names={"HF_TOKEN", "NOT_A_SECRET"}
    )

    assert (values, used) == ({"HF_TOKEN": "made-up-hf"}, {default.credential_id})
    assert vault.stored[default.credential_id]["last_used_at"] is not None
    assert vault.stored[spare.credential_id]["last_used_at"] is None


@pytest.mark.anyio
async def test_a_task_secret_takes_the_only_live_key(
    store: LocalFileSecretStore,
) -> None:
    """With one live key of the provider and no default, that key is used."""
    only = await saved(store, HUGGINGFACE, API_KEY, "made-up-only-hf")
    revoked = await saved(store, HUGGINGFACE, API_KEY, revoked_at=NOW)

    values, used = await resolve_task_secrets(
        Vault(only, revoked).session, store, user_id="owner", names=["HF_TOKEN"]
    )

    assert (values, used) == ({"HF_TOKEN": "made-up-only-hf"}, {only.credential_id})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("owners", "refusal"),
    [
        (
            [("someone-else", HUGGINGFACE), ("owner", OPENAI)],
            "^HF_TOKEN needs a Hugging Face token; save one in Settings > Credentials$",
        ),
        (
            [("owner", HUGGINGFACE), ("owner", HUGGINGFACE)],
            "^HF_TOKEN: more than one Hugging Face token is saved",
        ),
    ],
)
async def test_a_task_secret_is_missing_without_one_owned_key(
    store: LocalFileSecretStore,
    owners: list[tuple[str, CredentialProvider]],
    refusal: str,
) -> None:
    """Only someone else's key or another provider's, or two with no default, leave
    the task's secret missing, by name."""
    rows = [
        await saved(store, provider, API_KEY, user_id=user_id)
        for user_id, provider in owners
    ]

    with pytest.raises(TaskSecretMissing, match=refusal):
        await resolve_task_secrets(
            Vault(*rows).session, store, user_id="owner", names=["HF_TOKEN"]
        )


@pytest.mark.anyio
async def test_a_task_secret_whose_key_has_no_material_is_missing(
    store: LocalFileSecretStore,
) -> None:
    """The chosen key's own refusal is given beside the secret it leaves missing."""
    key = stored_key(HUGGINGFACE, API_KEY, secret_ref=unissued(), label="hf")

    with pytest.raises(
        TaskSecretMissing,
        match=r"^HF_TOKEN needs a Hugging Face token; .* \(credential 'hf' has no",
    ):
        await resolve_task_secrets(
            Vault(key).session, store, user_id="owner", names=["HF_TOKEN"]
        )
