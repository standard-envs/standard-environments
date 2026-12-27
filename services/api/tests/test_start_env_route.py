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
from ge_core.config import MeterSettings, Settings
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role

OPENAI = CredentialProvider.OPENAI
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
START = "team/launcher/start.sh"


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


async def _version(storage: Any, files: dict[str, bytes]) -> Task:
    """A stored version holding *files*, added by `owner`."""
    entries = []
    for path, data in sorted({"task.toml": b"", **files}.items()):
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


@pytest.mark.anyio
@pytest.mark.parametrize(
    "origin, declared",
    [
        ("https://inference.example", True),
        ("https://inference.example/v1", False),
        ("http://inference.example", False),
        ("https://localhost", False),
    ],
)
async def test_a_gateway_offer_needs_declared_names_and_a_vm_origin(
    bundle_storage: Any, origin: str, declared: bool
) -> None:
    """Offer BYOK only for a complete seat declaration and compatible origin."""
    version = await _version(
        bundle_storage,
        {
            START: b"#!/bin/sh\n",
            "task.toml": (
                b'[[metadata.team.members]]\nname="lead"\n'
                b'[[metadata.team.members]]\nname="other"'
            ),
            ".env.example": (
                b"TEAM_SEAT_LEAD_URL=\nTEAM_SEAT_LEAD_KEY=\n"
                b"# TEAM_SEAT_LEAD_AUTH=\nTEAM_SEAT_OTHER_URL=\n"
            ),
        },
    )
    key = stored_key(CredentialProvider.DEEPSEEK, secret_ref="unused-vault-ref")
    session = PageSession(version, key)
    settings = Settings(
        cheaperinference_byok_enabled=True,
        meter=MeterSettings(litellm_runtime_base_url=origin),
    )
    answer = await get_task_start_env(
        OWNER,
        session.session,
        bundle_storage,
        version.task_id,
        SimpleNamespace(settings=settings, gateway_route_lifecycle=object()),  # type: ignore[arg-type]
        None,
    )
    assert answer.gateway_seats == (["lead"] if declared else [])
    if declared:
        [offer] = answer.agent_logins
        assert offer.credential_id == key.credential_id
        assert "codex" in offer.gateway_clis
        assert "antigravity-cli" not in offer.gateway_clis
    else:
        assert not answer.agent_logins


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
        ("", {"claude", "listed", "unlisted", "openai"}),
        (ALLOWLIST, {"claude", "listed"}),
        (OFFLINE, set()),
    ],
    ids=["open", "allowlist", "offline"],
)
async def test_the_judge_is_offered_the_logins_its_verifier_can_reach(
    bundle_storage: Any, network: str, offered: set[str]
) -> None:
    """The verifier's own network decides, not the agents'; a proxy whose CLI needs a
    longer address than the saved one cannot be written as names."""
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
@pytest.mark.parametrize(
    ("toml", "sandbox_result", "expected_site_grades", "expected_required"),
    [
        (
            '[verifier.env]\nA = "${GRADER_FLAG:-}"\nB = "${REWARDKIT_JUDGE}"\n',
            ("gcpbatch", {"images": {"python:3.13": "r@sha256:a"}}),
            True,
            ["REWARDKIT_JUDGE"],
        ),
        (
            '[verifier.env]\nA = "${GRADER_FLAG:-}"\n',
            ("gcpbatch", {"graded_in_place": True}),
            False,
            [],
        ),
        (
            '[verifier.env]\nA = "${GRADER_FLAG}"\n',
            ("gcpbatch", {"images": {"python:3.13": "r@sha256:a"}}),
            False,
            ["GRADER_FLAG"],
        ),
        (
            '[verifier.env]\nA = "${GRADER_FLAG:-}"\n',
            RuntimeError("transient registry lookup failure"),
            False,
            [],
        ),
    ],
    ids=[
        "admitted",
        "sandbox-in-place-fallback",
        "unfillable-required-var",
        "transient-lookup-error",
    ],
)
async def test_start_env_reports_site_grades_verifier_rules_and_transient_fallback(
    bundle_storage: Any,
    monkeypatch: pytest.MonkeyPatch,
    toml: str,
    sandbox_result: Any,
    expected_site_grades: bool,
    expected_required: list[str],
) -> None:
    """Server admission and `start_sh_grading` verifier rules decide `site_grades`;
    transient errors keep the form usable and fail closed to script grading."""
    from ge_api.services import start_env

    task = await _version(
        bundle_storage, {START: b"#!/bin/sh\n", "task.toml": toml.encode()}
    )
    calls: list[dict[str, Any]] = []

    async def fake_resolve(*args: Any, **kwargs: Any) -> Any:
        """Record sandbox probe arguments and return or raise *sandbox_result*."""
        calls.append({"args": args, "kwargs": kwargs})
        if isinstance(sandbox_result, BaseException):
            raise sandbox_result
        return sandbox_result

    monkeypatch.setattr(start_env, "resolve_sandbox", fake_resolve)
    session = PageSession(task)

    answer = await _ask(session, bundle_storage)

    assert answer["site_grades"] is expected_site_grades
    assert answer["verifier_required_names"] == expected_required
    assert "GRADER_FLAG" in answer["verifier_in_place_names"]
    assert "REWARDKIT_JUDGE" in answer["verifier_in_place_names"]
    assert answer["judge_env_prefix"] == "JUDGE_ENV_"
    assert session.closed
    if expected_required != ["GRADER_FLAG"]:
        assert len(calls) == 1
        assert calls[0]["kwargs"]["start_sh"] is True
        assert calls[0]["kwargs"]["image_publisher"] is None
    else:
        assert calls == []
