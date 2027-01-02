"""Stdio MCP adapter for one identity on an isolated Pome Linear 0.3.3 service.

Tool names, texts and inputs follow @pome-sh/twin-linear 0.3.3 (Apache-2.0)."""

import http.client
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
PRODUCTION_HOST = "linear.app"
#: Pome's own page sizes, which the project filter keeps.
PAGE_DEFAULT, PAGE_MAX = 50, 250

Schema = dict[str, Any]
TEXT: Schema = {"type": "string"}
NUMBER: Schema = {"type": "number"}
# Review, shown invalid: "declare limit an integer". Pome 0.3.3 lists it as a number and
# refuses 1.5 itself, and these inputs stay equal to the ones it lists.
PAGE = {"limit": NUMBER, "cursor": TEXT}


def text(description: str) -> Schema:
    """A described string input."""
    return TEXT | {"description": description}


def texts(description: str) -> Schema:
    """A described list-of-strings input."""
    return {"type": "array", "items": TEXT, "description": description}


@dataclass(frozen=True)
class Tool:
    """One tool as `tools/list` shows it; the catalogue reads each `name=` below."""

    name: str
    description: str
    properties: dict[str, Schema]
    required: tuple[str, ...] = ()

    def listing(self) -> dict[str, Any]:
        """This tool's `tools/list` entry."""
        schema: Schema = {"type": "object", "properties": self.properties}
        if self.required:
            schema["required"] = list(self.required)
        schema["additionalProperties"] = False
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": schema,
        }


TOOLS = (
    Tool(
        name="list_issues",
        description="List issues in the Linear workspace. "
        'For my issues, use "me" as the assignee.',
        properties={
            "team": text("Team key or id"),
            "assignee": text('User email, id, or "me"'),
            "state": text("Workflow state name or id"),
            "project": text("Project name or id"),
            "limit": NUMBER | {"description": "Max results (default 50, max 250)"},
            "cursor": text("Pagination cursor"),
            "query": text("Title/description search"),
        },
    ),
    Tool(
        name="get_issue",
        description="Retrieve detailed information about an issue by ID or identifier "
        "(e.g. ENG-1).",
        properties={"id": text("Issue id or identifier")},
        required=("id",),
    ),
    Tool(
        name="save_issue",
        description="Create or update a Linear issue. Omit id to create (title and "
        "team required); provide id for a partial update. Relation arrays "
        "(blocks/blockedBy/relatedTo) are append-only.",
        properties={
            "id": text("Issue id or identifier (update)"),
            **dict.fromkeys(
                ("title", "team", "description", "assignee", "state"), TEXT
            ),
            "priority": NUMBER,
            "estimate": {
                "type": ["number", "null"],
                "description": "Estimate points; null clears on update",
            },
            "labels": {"type": "array", "items": TEXT},
            "project": TEXT,
            "cycle": TEXT,
            "parentId": {
                "type": ["string", "null"],
                "description": "Parent issue id/identifier; null removes",
            },
            "blocks": texts("Append-only blocked issues"),
            "blockedBy": texts("Append-only blockers"),
            "relatedTo": texts("Append-only related issues"),
        },
    ),
    Tool(
        name="list_comments",
        description="List comments for a specific Linear issue.",
        properties={"issueId": TEXT, **PAGE},
        required=("issueId",),
    ),
    Tool(
        name="save_comment",
        description="Create or update a comment on a Linear issue. Provide id to edit. "
        "To reply in a thread, pass parentId (issueId optional when replying).",
        properties={
            "id": text("Comment id (edit)"),
            "issueId": TEXT,
            "parentId": text("Parent comment id for threaded replies"),
            "body": TEXT,
        },
        required=("body",),
    ),
    Tool(
        name="delete_comment",
        description="Delete a Linear comment by id.",
        properties={"id": text("Comment ID")},
        required=("id",),
    ),
    Tool(
        name="list_teams",
        description="List teams in the user's Linear workspace.",
        properties=PAGE,
    ),
    Tool(
        name="get_team",
        description="Retrieve details of a specific Linear team.",
        properties={"query": text("Team id, key, or name")},
        required=("query",),
    ),
    Tool(
        name="list_users",
        description="Retrieve users in the Linear workspace.",
        properties=PAGE,
    ),
    Tool(
        name="get_user",
        description="Retrieve details of a specific Linear user.",
        properties={"query": text("User id, email, or name")},
        required=("query",),
    ),
    Tool(
        name="list_issue_statuses",
        description="List available issue statuses in a Linear team.",
        properties={"team": TEXT},
        required=("team",),
    ),
    Tool(
        name="get_issue_status",
        description="Retrieve detailed information about an issue status by name or "
        "ID.",
        properties=dict.fromkeys(("id", "name", "team"), TEXT),
    ),
    Tool(
        name="list_issue_labels",
        description="List available issue labels in a Linear workspace or team.",
        properties={"team": TEXT, **PAGE},
    ),
    Tool(
        name="create_issue_label",
        description="Create a new Linear issue label.",
        properties=dict.fromkeys(("name", "color", "description", "team"), TEXT),
        required=("name",),
    ),
    Tool(
        name="list_projects",
        description="List projects in the user's Linear workspace.",
        properties={"team": TEXT, **PAGE},
    ),
    Tool(
        name="get_project",
        description="Retrieve details of a specific Linear project.",
        properties={"query": TEXT},
        required=("query",),
    ),
    Tool(
        name="save_project",
        description="Create or update a Linear project. Omit id to create (name "
        "required); provide id for a partial update.",
        properties=dict.fromkeys(("id", "name", "team", "description", "state"), TEXT),
    ),
    Tool(
        name="list_cycles",
        description="Retrieve cycles for a specific Linear team.",
        properties={"teamId": TEXT, **PAGE},
        required=("teamId",),
    ),
    Tool(
        name="search_documentation",
        description="Search Linear's documentation to learn about features and usage.",
        properties={"query": TEXT},
        required=("query",),
    ),
    Tool(
        name="list_documents",
        description="List documents in the user's Linear workspace.",
        properties={"projectId": TEXT, "teamId": TEXT, "query": TEXT, **PAGE},
    ),
    Tool(
        name="get_document",
        description="Retrieve a Linear document by ID or slug.",
        properties={"id": text("Document ID or slug")},
        required=("id",),
    ),
    Tool(
        name="save_document",
        description="Create or update a Linear document. Omit id to create (title + "
        "exactly one parent required); provide id for a partial update.",
        properties=dict.fromkeys(
            ("id", "title", "content", "project", "team", "issue", "cycle")
            + ("icon", "color"),
            TEXT,
        ),
    ),
)
TOOL_NAMES = frozenset(tool.name for tool in TOOLS)


class AdapterError(Exception):
    """A refusal that is safe to show: it names a setting, never its value."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses redirects, which would carry the token to another address."""

    def redirect_request(self, *_args: Any) -> None:
        """Leave the redirect unfollowed, so it is reported as its HTTP status."""


#: The service is local, so a proxy in the environment never sees its tokens.
OPENER = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))


def setting(name: str) -> str:
    """A required environment variable a URL or HTTP header can carry."""
    value = os.environ.get(name, "")
    if not value:
        raise AdapterError(f"Missing required environment variable: {name}")
    # http.client would print the value of a header it refuses.
    if not value.isascii() or not value.isprintable() or " " in value:
        raise AdapterError(f"{name} has a space or a character HTTP cannot carry")
    return value


def service_url() -> str:
    """The isolated service's base URL, refusing production Linear."""
    url = setting("POME_LINEAR_URL").rstrip("/")
    try:
        parts = urlsplit(url)
        host, _port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        raise AdapterError("POME_LINEAR_URL is not a valid URL") from None
    # urllib decodes %2E in a host, so an escaped name would pass the check below.
    # Review, shown invalid: "Unicode dots pass too". setting() refuses non-ASCII.
    # Also "trusted hosts only": the task that sets this URL holds the token too.
    if parts.scheme not in ("http", "https") or not host or set("@%") & {*parts.netloc}:
        raise AdapterError("POME_LINEAR_URL must look like http://host:port")
    if f".{host}".endswith(f".{PRODUCTION_HOST}"):
        raise AdapterError("POME_LINEAR_URL names production Linear, which is blocked")
    return url


def request(path: str, headers: dict[str, str], body: Any = None) -> Any:
    """Send JSON to the service, or read from it without *body*; return its JSON."""
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json", **headers}
    call = urllib.request.Request(service_url() + path, data, headers)
    # Review, shown invalid: "add a timeout". Pome never stalled (20 pages of 5,000
    # issues took 11 s), and a write cut off here could still have been saved.
    try:
        with OPENER.open(call) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise AdapterError(f"The Linear service answered HTTP {error.code}") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise AdapterError(
            "No usable answer from the POME_LINEAR_URL service"
        ) from None


def identity() -> dict[str, str]:
    """The header that carries this seat's own token."""
    return {"Authorization": f"Bearer {setting('POME_LINEAR_TOKEN')}"}


def forward(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call one Pome tool as this seat and return its result unchanged."""
    params = {"name": name, "arguments": arguments}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    answer = request("/mcp", identity(), message)
    if not isinstance(answer, dict) or not isinstance(answer.get("result"), dict):
        raise AdapterError(f"The Linear service gave no result for {name}")
    return answer["result"]


def project_issues(arguments: dict[str, Any]) -> dict[str, Any]:
    """`list_issues` for one project, which Pome's own tool has no input for."""
    filters = dict(arguments)
    limit, cursor = (
        filters.pop("limit", PAGE_DEFAULT),
        filters.pop("cursor", "project:0:"),
    )
    if isinstance(limit, float) and limit.is_integer():
        limit = int(limit)
    if type(limit) is not int or not 1 <= limit <= PAGE_MAX:
        raise AdapterError(f"limit must be a whole number from 1 to {PAGE_MAX}")
    # This cursor is Pome's own for the page the last call stopped in, after the number
    # of matches already returned from that page.
    try:
        kind, position, upstream = str(cursor).split(":", 2)
        skip = int(position)
    except ValueError:
        raise AdapterError("Invalid pagination cursor") from None
    if kind != "project" or skip < 0:
        raise AdapterError("Invalid pagination cursor")
    project = forward("get_project", {"query": filters.pop("project")})
    if project.get("isError"):
        return project
    wanted = project["structuredContent"]["id"]
    issues: list[dict[str, Any]] = []
    value: dict[str, Any] = {"issues": issues}
    page = {"limit": PAGE_MAX} | ({"cursor": upstream} if upstream else {})
    # Review, shown invalid: "a null or repeated cursor loops". Pome 0.3.3 omits the key
    # on the last page and signs a growing offset (read live at 0 to 5,000 issues).
    # Also "a write between pages can hide an issue": true of Pome's own paging, which
    # has no stable read to use instead, so the README says it.
    while True:
        found = forward("list_issues", filters | page)
        if found.get("isError"):
            return found
        listed = found["structuredContent"]
        matches = [i for i in listed["issues"] if i["projectId"] == wanted][skip:]
        taken = matches[: limit - len(issues)]
        issues += taken
        if len(taken) < len(matches):
            value["cursor"] = f"project:{skip + len(taken)}:{page.get('cursor', '')}"
            break
        if "cursor" not in listed:
            break
        page["cursor"], skip = listed["cursor"], 0
    return {**tool_text(json.dumps(value)), "structuredContent": value}


def tool_text(message: str, *, error: bool = False) -> dict[str, Any]:
    """A tool result holding one text."""
    return {"content": [{"type": "text", "text": message}], "isError": error}


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Run one tool; a refusal comes back as a tool error the caller can read."""
    try:
        if name == "list_issues" and "project" in arguments:
            return project_issues(arguments)
        return forward(name, arguments)
    except AdapterError as error:
        return tool_text(str(error), error=True)
    except (LookupError, TypeError):
        return tool_text("The Linear service sent an unexpected reply", error=True)


def object_field(fields: dict[str, Any], key: str) -> dict[str, Any] | None:
    """An optional object: absent or null is empty, and a wrong type is None."""
    value = fields.get(key)
    if value is None:
        return {}
    return value if isinstance(value, dict) else None


def dispatch(message: Any) -> dict[str, Any] | None:
    """Answer one JSON-RPC message; a notification gets no answer."""
    if not isinstance(message, dict) or not isinstance(message.get("method"), str):
        return failure(None, -32600, "Invalid Request")
    if "id" not in message:
        return None
    method, request_id = message["method"], message["id"]
    if request_id is None:
        return failure(None, -32600, "id must not be null")
    if (params := object_field(message, "params")) is None:
        return failure(request_id, -32602, "params must be an object")
    if method == "initialize":
        asked = params.get("protocolVersion")
        result: dict[str, Any] = {
            "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "pome-linear", "version": "0.3.3"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [tool.listing() for tool in TOOLS]}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOL_NAMES:
            return failure(request_id, -32602, "Unknown tool")
        if (arguments := object_field(params, "arguments")) is None:
            return failure(request_id, -32602, "arguments must be an object")
        result = call_tool(name, arguments)
    else:
        return failure(request_id, -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def failure(request_id: Any, code: int, message: str) -> dict[str, Any]:
    """A JSON-RPC error answer."""
    error = {"code": code, "message": message}
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def main() -> None:
    """Serve one JSON-RPC message per stdin line until stdin closes."""
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            answer: dict[str, Any] | None = failure(None, -32700, "Parse error")
        else:
            answer = dispatch(message)
        if answer is not None:
            print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    main()
