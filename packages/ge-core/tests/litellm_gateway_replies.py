"""LiteLLM management replies, shaped as the pinned gateway sends them: keys as 1.100.4
does, model rows as 1.109.0 does."""

from __future__ import annotations

import json
from typing import Any

import httpx

#: The prices 1.109.0 drops from a written model_info and serves from litellm_params.
STRIPPED_PRICES = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)


class ModelRowGateway:
    """A 1.109.0 gateway's model rows, as a mock handler that records each path."""

    def __init__(self) -> None:
        """Start with no rows and no calls."""
        self.rows: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer one management call from the stored rows."""
        path = request.url.path
        self.calls.append(path)
        if path == "/model/info":
            return httpx.Response(200, json={"data": [*map(self._served, self.rows)]})
        body = json.loads(request.content)
        row_id = body["id"] if path == "/model/delete" else body["model_info"]["id"]
        held = self.rows.get(row_id)
        if path == "/model/delete":
            self.rows.pop(row_id, None)
            return httpx.Response(200, json={"message": "Model deleted"})
        if (held is None) == (path == "/model/update"):
            said = "UNIQUE constraint failed" if held else "model not found"
            return httpx.Response(500 if held else 400, json={"error": said})
        stored = held or {"litellm_params": {}, "model_info": {}}
        # An update keeps the stored value of a price field the body leaves out.
        kept = {
            k: v for k, v in stored["litellm_params"].items() if k in STRIPPED_PRICES
        }
        info = {k: v for k, v in body["model_info"].items() if k not in STRIPPED_PRICES}
        self.rows[row_id] = {
            "model_name": body["model_name"],
            "litellm_params": {**kept, **body["litellm_params"]},
            "model_info": {**stored["model_info"], **info},
        }
        return httpx.Response(200, json=self.rows[row_id])

    def _served(self, row_id: str) -> dict[str, Any]:
        """The row as /model/info lists it, its litellm_params prices in model_info."""
        row = self.rows[row_id]
        prices = {
            k: v for k, v in row["litellm_params"].items() if k in STRIPPED_PRICES
        }
        return {**row, "model_info": {**row["model_info"], **prices}}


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
