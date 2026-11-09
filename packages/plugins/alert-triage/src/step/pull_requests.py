"""Pull requests through the GitHub MCP server: the search and create tools, nothing else."""

import json
from dataclasses import dataclass
from typing import Any

from langchain_core.tools import BaseTool

from ..graph.alert_triage.redact import redact

PUBLISH_TOOLS = ("create_pull_request", "search_pull_requests")


def _body(result: Any) -> dict[str, Any]:
    """Read the JSON the server returns as text content."""
    content = result.content if hasattr(result, "content") else result
    parsed: dict[str, Any] = json.loads(content[0]["text"] if isinstance(content, list) else content)
    return parsed


@dataclass(frozen=True)
class PullRequests:
    """One repository's pull requests, given the server's two publish tools."""

    tools: dict[str, BaseTool]
    repo: str

    async def _call(self, name: str, **args: Any) -> dict[str, Any]:
        """Invoke one tool as a tool call, so the server's content blocks come back whole."""
        call = {"type": "tool_call", "name": name, "id": name, "args": args}
        return _body(await self.tools[name].ainvoke(call))

    async def find_open(self, ref: str) -> str | None:
        """Return the URL of an open pull request that names `ref`, if any."""
        owner, repo = self.repo.split("/")
        found = await self._call("search_pull_requests", query=f"is:open {ref}", owner=owner, repo=repo, perPage=1)
        items = found.get("items") or []
        return str(items[0]["html_url"]) if items else None

    async def open(self, *, title: str, head: str, base: str, body: str) -> str:
        """Open a ready pull request and return its URL."""
        owner, repo = self.repo.split("/")
        made = await self._call(
            "create_pull_request",
            owner=owner,
            repo=repo,
            title=redact(title),
            head=head,
            base=base,
            body=redact(body),
            draft=False,
        )
        return str(made["html_url"])
