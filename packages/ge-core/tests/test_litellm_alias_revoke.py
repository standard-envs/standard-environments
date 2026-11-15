"""Revoking a LiteLLM key by alias: a lookup first, a delete only when a key exists."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from uuid import UUID

import httpx
import pytest
from litellm_gateway_replies import key_list, missing_key

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError

ALIAS = f"ge-job-{UUID('11111111-1111-1111-1111-111111111111')}"
# LiteLLM's /key/list returns each key's SHA-256 token hash, never the key itself.
OLD_KEY_HASH = hashlib.sha256(b"sk-left-by-a-dead-worker").hexdigest()
DELETE_BY_ALIAS = ("POST", "/key/delete", {"key_aliases": [ALIAS]})


def _lookup(page: int) -> dict[str, str]:
    """The query revoke_virtual_key_alias sends for one /key/list page of ALIAS."""
    return {
        "key_alias": ALIAS,
        "size": "100",
        "page": str(page),
        "return_full_object": "true",
        "substring_matching": "false",
    }


async def _revoke_alias(
    respond: Callable[[httpx.Request], httpx.Response],
) -> list[tuple[str, str, object]]:
    """Revoke ALIAS against `respond`; return each call's method, path and payload."""
    calls: list[tuple[str, str, object]] = []

    def record(request: httpx.Request) -> httpx.Response:
        """Note the call's method, path and query or body, then answer it."""
        sent = (
            dict(request.url.params)
            if request.method == "GET"
            else json.loads(request.read())
        )
        calls.append((request.method, request.url.path, sent))
        return respond(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        await client.revoke_virtual_key_alias(ALIAS)
    return calls


async def test_revoking_an_alias_with_no_key_sends_no_delete() -> None:
    """A fresh alias gets one lookup and no delete LiteLLM would log as an error."""
    calls = await _revoke_alias(lambda _request: key_list(ALIAS))

    assert calls == [("GET", "/key/list", _lookup(1))]


async def test_an_alias_holding_a_key_is_deleted_by_alias() -> None:
    """A found key is deleted by its alias, so LiteLLM picks the keys at delete time."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Hold one key under ALIAS and delete it on request."""
        if request.url.path == "/key/list":
            return key_list(ALIAS, OLD_KEY_HASH)
        return httpx.Response(200, json={"deleted_keys": [ALIAS]})

    calls = await _revoke_alias(respond)

    assert calls == [("GET", "/key/list", _lookup(1)), DELETE_BY_ALIAS]


async def test_a_key_minted_between_the_lookup_and_the_delete_is_deleted_too() -> None:
    """A mint landing after a lookup that found a key is caught by the delete."""
    minted_late = hashlib.sha256(b"sk-minted-after-the-lookup").hexdigest()
    store = {OLD_KEY_HASH: ALIAS}

    def respond(request: httpx.Request) -> httpx.Response:
        """Act as LiteLLM's key table, with a mint landing right after the lookup."""
        if request.url.path == "/key/list":
            page = key_list(ALIAS, *[h for h, a in store.items() if a == ALIAS])
            store[minted_late] = ALIAS
            return page
        sent = json.loads(request.read())
        gone = [
            h
            for h, a in store.items()
            if a in sent.get("key_aliases", []) or h in sent.get("keys", [])
        ]
        for token in gone:
            del store[token]
        return httpx.Response(200, json={"deleted_keys": gone})

    await _revoke_alias(respond)

    assert store == {}


async def test_a_key_under_a_longer_alias_is_never_deleted() -> None:
    """A gateway that matched the alias as a substring cannot cause a delete."""
    other = hashlib.sha256(b"sk-another-job").hexdigest()

    calls = await _revoke_alias(lambda _request: key_list(f"{ALIAS}-trial-2", other))

    assert [call[1] for call in calls] == ["/key/list"]


async def test_revoking_an_alias_reads_on_until_a_page_holds_its_key() -> None:
    """A first page of loose matches does not end the lookup before ALIAS's key."""
    loose = [hashlib.sha256(f"sk-loose-{n}".encode()).hexdigest() for n in range(100)]

    def respond(request: httpx.Request) -> httpx.Response:
        """Fill page 1 with 100 loose matches and put ALIAS's own key on page 2."""
        if request.url.path == "/key/delete":
            return httpx.Response(200, json={"deleted_keys": [ALIAS]})
        if request.url.params["page"] == "1":
            return key_list(f"{ALIAS}-trial-2", *loose, page=1, pages=2, total=101)
        return key_list(ALIAS, OLD_KEY_HASH, page=2, pages=2, total=101)

    calls = await _revoke_alias(respond)

    assert [call[2] for call in calls] == [
        _lookup(1),
        _lookup(2),
        {"key_aliases": [ALIAS]},
    ]


async def test_a_listed_key_another_revoke_deleted_first_counts_as_revoked() -> None:
    """A key gone between the lookup and the delete is already revoked."""

    def respond(request: httpx.Request) -> httpx.Response:
        """List a key, then answer the delete as if it had just gone."""
        if request.url.path == "/key/list":
            return key_list(ALIAS, OLD_KEY_HASH)
        return missing_key()

    calls = await _revoke_alias(respond)

    assert [call[1] for call in calls] == ["/key/list", "/key/delete"]


def _row_without_alias() -> httpx.Response:
    """A full key row with a valid token whose alias LiteLLM left out."""
    page = key_list(ALIAS, OLD_KEY_HASH).json()
    del page["keys"][0]["key_alias"]
    return httpx.Response(200, json=page)


@pytest.mark.parametrize(
    ("answer", "error"),
    (
        (httpx.Response(503, text="gateway down"), r"/key/list\?.* returned HTTP 503"),
        (
            httpx.Response(200, json={"total_count": 0, "total_pages": 0}),
            "/key/list returned no key list",
        ),
        (
            httpx.Response(200, json={"keys": [OLD_KEY_HASH], "total_pages": 1}),
            "/key/list returned no key list",
        ),
        (_row_without_alias(), "/key/list returned no key list"),
        (
            httpx.Response(
                200, json={"keys": key_list(ALIAS, OLD_KEY_HASH).json()["keys"]}
            ),
            "/key/list returned no key list",
        ),
        (
            httpx.Response(
                200,
                json={
                    "keys": [],
                    "total_count": 0,
                    "current_page": 1,
                    "total_pages": True,
                },
            ),
            "/key/list returned no key list",
        ),
        (
            httpx.Response(
                200,
                json={
                    "keys": [],
                    "total_count": 0,
                    "current_page": 1,
                    "total_pages": -1,
                },
            ),
            "/key/list returned no key list",
        ),
    ),
    ids=(
        "unreachable",
        "no-keys",
        "bare-hashes",
        "no-alias",
        "no-total-pages",
        "boolean-total-pages",
        "negative-total-pages",
    ),
)
async def test_an_alias_lookup_that_fails_raises_and_deletes_nothing(
    answer: httpx.Response, error: str
) -> None:
    """A lookup that is unreachable or cannot confirm a key's alias fails."""
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the path and give the chosen answer."""
        calls.append(request.url.path)
        return answer

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError, match=error):
            await client.revoke_virtual_key_alias(ALIAS)

    assert calls == ["/key/list"]
