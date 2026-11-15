"""LiteLLM management replies, shaped as the pinned 1.100.4 gateway sends them."""

from __future__ import annotations

import httpx


def key_list(
    alias: str,
    *hashes: str,
    page: int = 1,
    pages: int | None = None,
    total: int | None = None,
) -> httpx.Response:
    """A /key/list?return_full_object=true page holding one key per token hash;
    `total` is the match count across every page, as LiteLLM reports it."""
    total_pages = pages if pages is not None else (1 if hashes else 0)
    return httpx.Response(
        200,
        json={
            "keys": [
                {
                    "token": token,
                    "key_alias": alias,
                    "key_name": "sk-...abcd",
                    "models": [],
                    "metadata": {},
                    "expires": "2026-11-30T20:25:45.823000Z",
                }
                for token in hashes
            ],
            "total_count": total if total is not None else len(hashes),
            "current_page": page,
            "total_pages": total_pages,
        },
    )


def missing_key() -> httpx.Response:
    """LiteLLM's /key/delete answer when none of the named keys exists."""
    return httpx.Response(
        404,
        json={
            "error": {
                "message": "{'error': 'No keys found'}",
                "type": "internal_server_error",
                "param": "None",
                "code": "404",
            }
        },
    )
