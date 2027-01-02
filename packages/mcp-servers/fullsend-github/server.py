"""Stdio MCP tools for one identity on a shared Fullsend GitHub emulator."""

import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
Schema = dict[str, Any]
TEXT = {"type": "string"}
TYPES: Schema = {
    **dict.fromkeys(
        [
            "issue_number",
            "pull_number",
            "review_id",
            "page",
            "per_page",
            "line",
            "position",
            "in_reply_to_id",
        ],
        {"type": "integer"},
    ),
    "draft": {"type": "boolean"},
    "labels": {"type": "array", "items": TEXT},
    "assignees": {"type": "array", "items": TEXT},
    "comments": {"type": "array", "items": {"type": "object"}},
    "output": {"type": "object"},
    "content": {**TEXT, "description": "Base64-encoded file content"},
    "expected_head_sha": {**TEXT, "description": "Exact head SHA you reviewed"},
}


@dataclass(frozen=True)
class Tool:
    """A REST operation and the inputs shared by its schema and dispatcher."""

    name: str
    route: str
    required: str = ""
    optional: str = ""
    admin_only: bool = False

    def listing(self) -> Schema:
        """Expose repository and route parameters alongside body or query fields."""
        required = [
            "owner",
            "repo",
            *re.findall(r"{(\w+)}", self.route),
            *self.required.split(),
        ]
        fields = required + self.optional.split()
        return {
            "name": self.name,
            "description": self.name.replace("_", " ").capitalize(),
            "inputSchema": {
                "type": "object",
                "required": required,
                "additionalProperties": False,
                "properties": {key: TYPES.get(key, TEXT) for key in fields},
            },
        }


PAGE = "page per_page"
ISSUE = "labels assignees"
TOOLS = (
    Tool(name="get_repository", route="GET"),
    Tool(name="list_branches", route="GET /branches", optional=PAGE),
    Tool(name="create_branch", route="POST /git/refs", required="branch sha"),
    Tool(name="list_commits", route="GET /commits", optional="sha path " + PAGE),
    Tool(name="get_commit", route="GET /commits/{ref}"),
    Tool(name="get_file_contents", route="GET /contents/{path}", optional="ref"),
    Tool(
        name="create_or_update_file",
        route="PUT /contents/{path}",
        required="message content branch",
        optional="sha",
    ),
    Tool(name="list_issues", route="GET /issues", optional="state " + PAGE),
    Tool(name="get_issue", route="GET /issues/{issue_number}"),
    Tool(
        name="create_issue",
        route="POST /issues",
        required="title",
        optional="body " + ISSUE,
    ),
    Tool(
        name="update_issue",
        route="PATCH /issues/{issue_number}",
        optional="title body state " + ISSUE,
    ),
    Tool(
        name="list_issue_comments",
        route="GET /issues/{issue_number}/comments",
        optional=PAGE,
    ),
    Tool(
        name="add_issue_comment",
        route="POST /issues/{issue_number}/comments",
        required="body",
    ),
    Tool(
        name="list_pull_requests",
        route="GET /pulls",
        optional="state head base " + PAGE,
    ),
    Tool(name="get_pull_request", route="GET /pulls/{pull_number}"),
    Tool(
        name="create_pull_request",
        route="POST /pulls",
        required="title head base",
        optional="body draft",
    ),
    Tool(
        name="update_pull_request",
        route="PATCH /pulls/{pull_number}",
        # Fullsend retains reviews when the base changes. Use a new PR instead.
        optional="title body state draft",
    ),
    Tool(
        name="get_pull_request_files",
        route="GET /pulls/{pull_number}/files",
    ),
    Tool(
        name="get_pull_request_comments",
        route="GET /issues/{pull_number}/comments",
        optional=PAGE,
    ),
    Tool(
        name="list_pull_request_review_comments",
        route="GET /pulls/{pull_number}/comments",
        optional=PAGE,
    ),
    Tool(
        name="create_pull_request_review_comment",
        route="POST /pulls/{pull_number}/comments",
        required="body path",
        optional="commit_id position line side in_reply_to_id",
    ),
    Tool(
        name="list_pull_request_reviews",
        route="GET /pulls/{pull_number}/reviews",
        optional=PAGE,
    ),
    Tool(
        name="create_pull_request_review",
        route="POST /pulls/{pull_number}/reviews",
        required="event",
        optional="body commit_id comments",
    ),
    Tool(
        name="dismiss_pull_request_review",
        route="PUT /pulls/{pull_number}/reviews/{review_id}/dismissals",
        required="message",
    ),
    Tool(
        name="get_pull_request_checks", route="GET /pulls/{pull_number}", optional=PAGE
    ),
    Tool(
        name="create_check_run",
        admin_only=True,
        route="POST /check-runs",
        required="name head_sha",
        optional="status conclusion details_url output external_id",
    ),
    Tool(
        name="create_commit_status",
        admin_only=True,
        route="POST /statuses/{sha}",
        required="state",
        optional="context description target_url",
    ),
    Tool(
        name="merge_pull_request",
        route="PUT /pulls/{pull_number}/merge",
        required="expected_head_sha",
        optional="merge_method commit_title commit_message",
    ),
)
BY_NAME = {tool.name: tool for tool in TOOLS}


class AdapterError(Exception):
    """A refusal that is safe to show: it names a setting, never its value."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses redirects, which would carry the token to another address."""

    def redirect_request(self, *_args: Any) -> None:
        """Leave the redirect unfollowed, so it is reported as its HTTP status."""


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
    """The isolated service's base URL, refusing production GitHub."""
    # setting rejects non-ASCII hosts before IDNA can map Unicode separators.
    url = setting("GITHUB_API_URL").rstrip("/")
    try:
        parts = urlsplit(url)
        host, _port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        raise AdapterError("GITHUB_API_URL is not a valid URL") from None
    # urllib decodes %2E in a host, so an escaped name would pass the check below.
    if parts.scheme not in ("http", "https") or not host or set("@%") & {*parts.netloc}:
        raise AdapterError("GITHUB_API_URL must look like http://host:port")
    if f".{host}".endswith(".github.com"):
        raise AdapterError("GITHUB_API_URL names production GitHub, which is blocked")
    return url


def request(
    method: str,
    path: str,
    body: Schema | None = None,
    *,
    token: str | None = None,
    protection: bool = False,
) -> Any:
    """Send a REST request without exposing raw exception text or response errors."""
    url = service_url() + path
    headers = {"Content-Type": "application/json"}
    if token is None:
        token = setting("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    call = urllib.request.Request(url, data, headers, method=method)
    # A timed-out write can still commit. The trial owns the deadline for this
    # process, including the time it spends waiting for the local service.
    try:
        with OPENER.open(call) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        # Fullsend maps missing protection and a missing branch to the same 404.
        if protection and error.code == 404:
            branch = request("GET", path.removesuffix("/protection"))
            if branch["protected"] is False:
                return {}
        raise AdapterError(f"Fullsend answered HTTP {error.code}") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise AdapterError("No usable answer from GITHUB_API_URL") from None


def segment(value: Any) -> str:
    """Encode a required path parameter."""
    if not value or str(value) in {".", ".."}:
        raise AdapterError("Invalid path parameter")
    return quote(str(value), safe="")


def check_reviews(repo: str, pull: str, pr: Schema) -> None:
    """Count each user's latest submitted review across Fullsend's REST pages."""
    base = segment(pr["base"]["ref"])
    protection = request("GET", f"{repo}/branches/{base}/protection", protection=True)
    rule = protection.get("required_pull_request_reviews")
    # Fullsend applies the branch approval policy even with stale dismissal off.
    # For stale checks, use the PR response head in place of the cached SHA.
    if not rule or not rule["dismiss_stale_reviews"]:
        return
    latest = {}
    page = 1
    while True:
        reviews = request("GET", f"{pull}/reviews?page={page}&per_page=100")
        for review in reviews:
            if review["state"] != "PENDING":
                latest[review["user"]["id"]] = review
        if len(reviews) < 100:
            break
        page += 1
    approvals = sum(
        r["state"] == "APPROVED" and r["commit_id"] == pr["head"]["sha"]
        for r in latest.values()
    )
    if approvals < rule["required_approving_review_count"]:
        raise AdapterError("Insufficient approvals for the current head SHA")


def authorize_write(tool: Tool, repo: str, path: str, params: Schema) -> None:
    """Check repository access and branch policy before forwarding a write."""
    user = request("GET", "/user")
    login = segment(user["login"])
    access = request("GET", f"{repo}/collaborators/{login}/permission")
    admin = user.get("site_admin") is True or access["permission"] == "admin"
    if not admin and access["permission"] != "write":
        raise AdapterError("This tool requires write permission")
    if tool.admin_only and not admin:
        raise AdapterError("Publishing CI results requires admin permission")

    if tool.name == "create_or_update_file":
        # Fullsend's contents endpoint does not enforce branch protection.
        branch = params["branch"]
        target = request("GET", f"{repo}/branches/{segment(branch)}")
        if target["name"] != branch or target["protected"] is not False:
            raise AdapterError("File writes require an unprotected branch")
    elif tool.name == "merge_pull_request":
        pull = path.removesuffix("/merge")
        pr = request("GET", pull)
        expected = params["expected_head_sha"]
        if not expected or expected != pr["head"]["sha"]:
            raise AdapterError("expected_head_sha does not match the current head SHA")
        check_reviews(repo, pull, pr)


def forward(tool: Tool, params: Schema) -> Any:
    """Map tool inputs to path, query and JSON fields."""
    schema = tool.listing()["inputSchema"]
    for key in schema["required"]:
        if key not in params:
            raise AdapterError(f"Missing argument: {key}")
    if params.keys() - schema["properties"].keys():
        raise AdapterError("Unknown argument")
    repo = f"/repos/{segment(params.pop('owner'))}/{segment(params.pop('repo'))}"
    method, _, route = tool.route.partition(" ")
    path = repo + route.format(
        **{k: segment(params.pop(k)) for k in re.findall(r"{(\w+)}", route)}
    )
    if method != "GET":
        authorize_write(tool, repo, path, params)
    if tool.name == "merge_pull_request":
        # Fullsend 344fa298 does not compare sha atomically. A local lock would
        # miss native Git writers, so the trial must serialize writes during merge.
        params["sha"] = params.pop("expected_head_sha")
    query = "?" + urlencode(params) if method == "GET" and params else ""
    if tool.name == "get_pull_request_checks":
        sha = segment(request("GET", path)["head"]["sha"])
        commit = f"{repo}/commits/{sha}"
        return {
            "check_runs": request("GET", commit + "/check-runs" + query),
            "status": request("GET", commit + "/status"),
        }
    if tool.name == "create_branch":
        params["ref"] = "refs/heads/" + params.pop("branch")
    if method == "GET":
        return request(method, path + query)
    return request(method, path, params)


def call_tool(name: str, arguments: Schema) -> Schema:
    """Return REST JSON as MCP text, or a safe tool error."""
    try:
        result = forward(BY_NAME[name], dict(arguments))
        return tool_text(json.dumps(result))
    except AdapterError as error:
        return tool_text(str(error), error=True)
    except (LookupError, TypeError, ValueError, AttributeError):
        return tool_text("Invalid arguments or Fullsend response", error=True)


def tool_text(message: str, *, error: bool = False) -> dict[str, Any]:
    """A tool result holding one text."""
    return {"content": [{"type": "text", "text": message}], "isError": error}


def object_field(fields: dict[str, Any], key: str) -> dict[str, Any] | None:
    """An optional object: absent or null is empty, and a wrong type is None."""
    value = fields.get(key)
    if value is None:
        return {}
    return value if isinstance(value, dict) else None


def dispatch(message: Any) -> dict[str, Any] | None:
    """Answer one JSON-RPC message; a notification gets no answer."""
    if (
        not isinstance(message, dict)
        or message.get("jsonrpc") != "2.0"
        or not isinstance(message.get("method"), str)
    ):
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
            "serverInfo": {"name": "fullsend-github", "version": "0.1.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [tool.listing() for tool in TOOLS]}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in BY_NAME:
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
