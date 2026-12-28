"""What the task page is told about the `.env` of a version's own start.sh."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from credential_vault_support import NOW, Vault, stored_key
from fastapi import HTTPException

from ge_api.db.tables import Task
from ge_api.routers.tasks import get_task_start_env
from ge_core.config import Settings
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

OPENAI = CredentialProvider.OPENAI
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
START = "team/launcher/start.sh"
PACKAGE = b'\n[metadata.ge]\nlauncher = "package"\n'


class PageSession(Vault):
    """The saved logins, and the one task row its visibility query finds."""

    def __init__(self, task: Task | None, *rows: Any) -> None:
        """Hold *task* beside the vault's *rows*."""
        super().__init__(*rows)
        self.task = task
        self.closed = False

    async def scalar(self, statement: Any) -> Any:
        """The task the page asks for, as the visibility query would return it."""
        assert statement.column_descriptions[0]["entity"] is Task
        return self.task

    async def close(self) -> None:
        """Note that the connection went back before storage was read."""
        self.closed = True


async def _version(
    storage: Any, files: dict[str, bytes], launcher: bytes = PACKAGE
) -> Task:
    """A stored version holding *files*, added by `owner` and run by *launcher*."""
    entries = []
    files = files | {"task.toml": files.get("task.toml", b"") + launcher}
    for path, data in sorted(files.items()):
        blob = await storage.put_bytes(data)
        entries.append(LayerEntry(path=path, digest=blob.digest, size=blob.size_bytes))
    manifest = await storage.put_bytes(encode_layer_manifest(tuple(entries)))
    return Task(task_id=uuid4(), contributor_id="owner", archive_digest=manifest.digest)


async def _ask(
    session: PageSession, storage: Any, principal: Principal = OWNER
) -> dict[str, Any]:
    """The route's answer as the page receives it."""
    task_id = session.task.task_id if session.task else uuid4()
    answer = await get_task_start_env(
        principal,
        session.session,
        storage,
        task_id,
        SimpleNamespace(settings=Settings()),  # type: ignore[arg-type]
        None,
    )
    return answer.model_dump(mode="json")


@pytest.mark.anyio
async def test_the_page_never_asks_for_the_teams_proxy(bundle_storage: Any) -> None:
    """It is in the person's vault, so its address, key and file have no row."""
    example = b"LANE_PROXY=\nLANE_PROXY_KEY=\nLANE_PROXY_ENV_FILE=\nOTHER=\n"
    task = await _version(
        bundle_storage, {START: b"#!/bin/sh\n", ".env.example": example}
    )
    proxy = stored_key(OPENAI, CredentialKind.API_PROXY, secret_ref="vault-proxy")
    asked = []
    for rows in ([proxy], []):
        answer = await _ask(PageSession(task, *rows), bundle_storage)
        asked.append([row["name"] for row in answer["names"]])
    assert asked == [["OTHER"], ["OTHER"]]


@pytest.mark.anyio
@pytest.mark.parametrize("launcher", [b"", b'[metadata.ge]\nlauncher = "team"\n'])
async def test_a_version_its_script_does_not_launch_has_no_form(
    bundle_storage: Any, launcher: bytes
) -> None:
    """A script beside one agent, or a team the platform starts, is not offered."""
    task = await _version(bundle_storage, {START: b"#!/bin/sh\n"}, launcher)
    with pytest.raises(HTTPException) as refused:
        await _ask(PageSession(task), bundle_storage)
    assert refused.value.status_code == 404


@pytest.mark.anyio
async def test_the_page_gets_the_names_and_the_logins_that_fit(
    bundle_storage: Any,
) -> None:
    """The package's own names, live ones first, and what each saved login of the caller
    can fill: never a sign-in file, a dead login or another person's."""
    task = await _version(
        bundle_storage,
        {
            START: b"#!/bin/sh\n",
            ".env.example": b"# SEAT=\nPROXY=\n",
            "team/launcher/.env.example": b"PROXY=\nJUDGE=claude\n",
        },
    )
    key = stored_key(secret_ref="vault-key", label="work")
    proxy = stored_key(
        OPENAI, CredentialKind.API_PROXY, secret_ref="vault-proxy", label="box"
    )
    session = PageSession(
        task,
        key,
        proxy,
        stored_key(OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, secret_ref="vault-file"),
        stored_key(secret_ref="vault-old", revoked_at=NOW),
        stored_key(secret_ref="vault-past", expires_at=NOW - timedelta(days=1)),
        stored_key(secret_ref="vault-theirs", user_id="stranger"),
    )

    answer = await _ask(session, bundle_storage)

    assert answer["names"] == [
        {"name": "PROXY", "optional": False},
        {"name": "JUDGE", "optional": False},
        {"name": "SEAT", "optional": True},
    ]
    assert {
        (UUID(login["credential_id"]), login["label"], login["part"])
        for login in answer["logins"]
    } == {
        (key.credential_id, "work", "key"),
        (proxy.credential_id, "box", "address"),
        (proxy.credential_id, "box", "key"),
    }
    assert "vault-" not in str(answer)
    assert session.closed


@pytest.mark.anyio
async def test_each_login_names_the_agents_it_can_go_to(bundle_storage: Any) -> None:
    """A proxy goes to a CLI that takes an address, a key to its own provider's CLIs,
    and a login with no address to send it to goes to none."""
    task = await _version(bundle_storage, {START: b"#!/bin/sh\n"})
    key = stored_key(secret_ref="vault-key")
    proxy = stored_key(OPENAI, CredentialKind.API_PROXY, secret_ref="vault-proxy")
    router = stored_key(CredentialProvider.OPENROUTER, secret_ref="vault-router")
    cursor = stored_key(CredentialProvider.CURSOR, secret_ref="vault-cursor")
    files = stored_key(
        OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, secret_ref="vault-file"
    )

    answer = await _ask(
        PageSession(task, key, proxy, router, cursor, files), bundle_storage
    )

    clis = {
        UUID(row["credential_id"]): set(row["clis"]) for row in answer["agent_logins"]
    }
    assert clis.keys() == {key.credential_id, proxy.credential_id, router.credential_id}
    assert "codex" in clis[key.credential_id]
    assert {"codex", "claude", "claude-code", "pi"} <= clis[proxy.credential_id]
    # Only our own gateway serves another provider's key to these.
    assert not {"claude", "claude-code"} & clis[key.credential_id]
    assert not {"claude", "claude-code", "codex"} & clis[router.credential_id]


ALLOWLIST = """
[verifier.environment]
network_mode = "allowlist"
allowed_hosts = ["*.anthropic.com", "box.example.com"]
[environment]
network_mode = "public"
"""
OFFLINE = """
[verifier.environment]
network_mode = "no-network"
[environment]
network_mode = "public"
"""


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("network", "offered"),
    [
        ("", {"claude", "listed", "unlisted", "odd", "openai"}),
        (ALLOWLIST, {"claude", "listed", "unlisted"}),
        (OFFLINE, set()),
    ],
    ids=["open", "allowlist", "offline"],
)
async def test_the_judge_is_offered_the_logins_its_verifier_can_reach(
    bundle_storage: Any, network: str, offered: set[str]
) -> None:
    """The verifier's own network decides, not the agents', and an allowlist takes any
    proxy Harbor can name; one whose CLI needs a longer address has no names."""
    anthropic, kind = CredentialProvider.ANTHROPIC, CredentialKind.API_PROXY
    keys = {
        "claude": stored_key(
            anthropic, CredentialKind.OAUTH_SUBSCRIPTION, secret_ref="vault-claude"
        ),
        "listed": stored_key(
            anthropic, kind, secret_ref="v-1", proxy_url="https://box.example.com"
        ),
        "unlisted": stored_key(
            anthropic, kind, secret_ref="v-2", proxy_url="https://other.example.com"
        ),
        "odd": stored_key(
            anthropic, kind, secret_ref="v-5", proxy_url="https://my_box.example.com"
        ),
        "openai": stored_key(secret_ref="v-3"),
        "codex proxy": stored_key(
            OPENAI, kind, secret_ref="v-4", proxy_url="https://box.example.com"
        ),
    }
    task = await _version(
        bundle_storage, {START: b"#!/bin/sh\n", "task.toml": network.encode()}
    )

    answer = await _ask(PageSession(task, *keys.values()), bundle_storage)

    names = {str(key.credential_id): name for name, key in keys.items()}
    env = {
        names[row["credential_id"]]: {
            name: entry["part"] for name, entry in row["env"].items()
        }
        for row in answer["judge_logins"]
    }
    proxy = {
        "JUDGE_ENV_ANTHROPIC_API_KEY": "key",
        "JUDGE_ENV_ANTHROPIC_BASE_URL": "address",
    }
    expected = {
        "claude": {"JUDGE_ENV_CLAUDE_CODE_OAUTH_TOKEN": "key"},
        "listed": proxy,
        "unlisted": proxy,
        "odd": proxy,
        "openai": {"JUDGE_ENV_OPENAI_API_KEY": "key"},
    }
    assert env == {name: expected[name] for name in offered}


@pytest.mark.anyio
@pytest.mark.parametrize("held", [b"[verifier", b"[verifier]\ntimeout_sec = 'x'\n"])
async def test_a_task_toml_harbor_cannot_read_offers_the_judge_no_login(
    bundle_storage: Any, held: bytes
) -> None:
    """The rest of the page's answer does not need the verifier's network."""
    task = await _version(bundle_storage, {START: b"#!/bin/sh\n", "task.toml": held})

    answer = await _ask(
        PageSession(task, stored_key(secret_ref="vault-key")), bundle_storage
    )

    assert answer["judge_logins"] == []
    assert len(answer["logins"]) == len(answer["agent_logins"]) == 1


@pytest.mark.anyio
async def test_a_package_with_no_example_still_offers_the_logins(
    bundle_storage: Any,
) -> None:
    """A start.sh with no `.env.example` runs too: its names are the person's to add."""
    task = await _version(bundle_storage, {START: b"#!/bin/sh\n"})

    answer = await _ask(
        PageSession(task, stored_key(secret_ref="vault-key")), bundle_storage
    )

    assert answer["names"] == []
    assert len(answer["logins"]) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "principal"),
    [
        (START, Principal(user_id="stranger", role=Role.CONTRIBUTOR)),
        (START, Principal(user_id="admin", role=Role.ADMIN)),
        ("start.sh", OWNER),
    ],
    ids=["someone-else", "admin", "no-launcher"],
)
async def test_whoever_the_launch_would_refuse_is_told_nothing(
    bundle_storage: Any, path: str, principal: Principal
) -> None:
    """Another person, an admin included, and a version with no launcher get a 404, so
    the page shows no option."""
    task = await _version(bundle_storage, {path: b"#!/bin/sh\n"})

    with pytest.raises(HTTPException) as refused:
        await _ask(PageSession(task), bundle_storage, principal)

    assert refused.value.status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    "damaged", ["file", "manifest", "layout", "size", "file-gone", "manifest-gone"]
)
async def test_a_bundle_that_cannot_be_read_is_a_conflict(
    bundle_storage: Any, monkeypatch: pytest.MonkeyPatch, damaged: str
) -> None:
    """An object that is gone or no longer matches and a manifest that does not decode
    answer 409, as the tree and file routes do, and so does a file over its cap."""
    task = await _version(bundle_storage, {START: b"#!/bin/sh\n"})
    if damaged == "layout":
        task.archive_digest = (await bundle_storage.put_bytes(b"{}")).digest
    elif damaged == "size":
        monkeypatch.setattr("ge_core.task_tree.SMALL_OBJECT_BYTES", 1)
    elif damaged == "manifest-gone":
        bundle_storage._path_for(task.archive_digest).unlink()
    elif damaged == "file-gone":
        start = await bundle_storage.put_bytes(b"#!/bin/sh\n")
        bundle_storage._path_for(start.digest).unlink()
    else:
        read = bundle_storage.get_prefix

        async def changed(digest: str, size: int) -> bytes:
            """The stored bytes, one of them changed in the damaged object."""
            data = await read(digest, size)
            hit = (digest == task.archive_digest) == (damaged == "manifest")
            return data[:-1] + b"?" if hit and size > 1 else data

        monkeypatch.setattr(bundle_storage, "get_prefix", changed)

    with pytest.raises(HTTPException) as refused:
        await _ask(PageSession(task), bundle_storage)

    assert refused.value.status_code == 409


@pytest.mark.anyio
async def test_a_version_stored_as_one_tarball_shows_no_option(
    bundle_storage: Any,
) -> None:
    """A tarball is not read file by file, so its page gets a 404 and shows no error."""
    task = await _version(bundle_storage, {START: b"#!/bin/sh\n"})
    task.archive_digest = (await bundle_storage.put_bytes(b"\x1f\x8bmade up")).digest

    with pytest.raises(HTTPException) as refused:
        await _ask(PageSession(task), bundle_storage)

    assert refused.value.status_code == 404


@pytest.mark.anyio
async def test_start_env_refuses_unreviewed_foreign_fork_and_allows_reviewed_ancestor(
    bundle_storage: Any,
) -> None:
    """GET /tasks/{id}/start-env hides start.sh on an unreviewed foreign fork."""
    parent_digest = "sha256:" + "b" * 64
    task = await _version(bundle_storage, {START: b"#!/bin/sh\n"})
    task.state = ReviewState.DRAFT
    task.visibility = TaskVisibility.PRIVATE
    task.forked_from_digest = parent_digest

    class LineagePageSession(PageSession):
        """PageSession that also answers the fork-lineage recursive CTE."""

        def __init__(self, rows: list[Any], *creds: Any) -> None:
            """Store CTE *rows* alongside the task and vault credentials."""
            super().__init__(task, *creds)
            self._rows = rows

        async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            """Return the mock lineage CTE rows."""
            return SimpleNamespace(all=lambda: self._rows)

    unreviewed_foreign = SimpleNamespace(
        digest=parent_digest,
        contributor_id="attacker",
        state=ReviewState.DRAFT.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )
    with pytest.raises(HTTPException) as refused:
        await _ask(LineagePageSession([unreviewed_foreign]), bundle_storage, OWNER)
    assert refused.value.status_code == 404

    accepted_foreign = SimpleNamespace(
        digest=parent_digest,
        contributor_id="attacker",
        state=ReviewState.ACCEPTED.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )
    answer = await _ask(
        LineagePageSession([accepted_foreign], stored_key(secret_ref="vault-key")),
        bundle_storage,
        OWNER,
    )
    assert len(answer["logins"]) == 1
