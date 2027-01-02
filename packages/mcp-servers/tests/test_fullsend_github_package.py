"""Catalogue and REST contracts for the standalone Fullsend adapter."""

import http.client
import importlib.util
import io
import json
import re
import subprocess
import sys
import tomllib
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError

import pytest
from harbor.models.task.config import EnvironmentConfig

from ge_api.services.image_spec import load_component
from ge_api.services.mcp_catalog import describe
from ge_cli_core.harness_package import local_files, pack, scan_source, unpack

ROOT = Path(__file__).resolve().parents[3]
SERVER = ROOT / "packages/mcp-servers/fullsend-github/server.py"
BOOT = ROOT / "packages/mcp-servers/fullsend-github/backing-service/bootstrap.py"
PACKAGE = SERVER.parent
TOOLS = set(
    [
        "get_repository",
        "list_branches",
        "create_branch",
        "list_commits",
        "get_commit",
        "get_file_contents",
        "create_or_update_file",
        "list_issues",
        "get_issue",
        "create_issue",
        "update_issue",
        "list_issue_comments",
        "add_issue_comment",
        "list_pull_requests",
        "get_pull_request",
        "create_pull_request",
        "update_pull_request",
        "get_pull_request_files",
        "get_pull_request_comments",
        "list_pull_request_review_comments",
        "create_pull_request_review_comment",
        "list_pull_request_reviews",
        "create_pull_request_review",
        "dismiss_pull_request_review",
        "get_pull_request_checks",
        "create_check_run",
        "create_commit_status",
        "merge_pull_request",
    ]
)


def test_archive():
    """The same archive a publisher sends advertises the full adapter."""
    assert SERVER.is_file()
    files = local_files(PACKAGE)
    assert set(files) == {
        "server.py",
        "README.md",
        "LICENSE",
        ".env.example",
        "component.toml",
        "pyproject.toml",
        "harbor.example.toml",
        "backing-service/bootstrap.py",
    }
    scan_source(files)
    assert unpack(pack(files)) == files
    metadata = describe(files)
    assert set(metadata.tool_names) == TOOLS
    assert metadata.license == "Apache-2.0"
    assert b"END OF TERMS AND CONDITIONS" in files["LICENSE"]
    assert "GitHub" in (metadata.description or "")
    source = b"\n".join(files.values()).replace(
        b"344fa29825afc4cd8ef5804a55d1647804436fe7", b""
    )
    assert not re.search(
        rb"\bSTA-\d+\b|/(workspace|Users|home)/|\b[0-9a-f]{40}\b|@example\.test", source
    )


def test_launch_files():
    """The image descriptor needs no installation, and Harbor launches stdio."""
    component = load_component(PACKAGE)
    assert component["run"] == "python3 -u server.py"
    assert component["install"] == component["system_packages"] == []
    assert "env" not in component
    assert (PACKAGE / ".env.example").read_text().splitlines() == [
        "GITHUB_API_URL=",
        "GITHUB_TOKEN=",
    ]
    config = tomllib.loads((PACKAGE / "harbor.example.toml").read_text())
    environment = EnvironmentConfig.model_validate(config["environment"])
    assert environment.env == {}
    (entry,) = environment.mcp_servers
    assert (entry.transport, entry.command, entry.args) == (
        "stdio",
        "python3",
        ["-u", "/opt/mcps/fullsend-github/server.py"],
    )


REPO = {"owner": "demo", "repo": "sample"}
PULL = {**REPO, "pull_number": 7}
HEAD = "a" * 40
MERGE = {**PULL, "expected_head_sha": HEAD}
API = "http://fullsend:8000/api/v3"


def load(path):
    """Load the published script directly without requiring a package install."""
    spec = importlib.util.spec_from_file_location(f"fullsend_{path.stem}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_offline():
    """Initialize and list without environment, then refuse a real operation."""
    messages: list[dict[str, object]] = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_repository", "arguments": REPO},
        },
    ]
    lines = [json.dumps({"jsonrpc": "2.0", **m}) for m in messages]
    run = subprocess.run(
        [sys.executable, "-u", str(SERVER)],
        input="\n".join(lines),
        capture_output=True,
        env={},
        text=True,
        timeout=3,
        check=True,
    )
    init, listed, call = map(json.loads, run.stdout.splitlines())
    assert init["result"]["protocolVersion"] == "2025-03-26"
    schemas = {tool["name"]: tool["inputSchema"] for tool in listed["result"]["tools"]}
    assert schemas.keys() == TOOLS
    assert set(schemas["merge_pull_request"]["required"]) == MERGE.keys()
    assert call["result"]["isError"] and "GITHUB_API_URL" in str(call)


@pytest.fixture
def server(monkeypatch):
    """Set local synthetic credentials without inheriting host GitHub settings."""
    monkeypatch.setenv("GITHUB_API_URL", API)
    monkeypatch.setenv("GITHUB_TOKEN", "seat-value")
    return load(SERVER)


@pytest.mark.parametrize(
    "url",
    [
        None,
        API,
        "https://api.github.com",
        "https://github.com",
        "https://GitHub.COM.:443",
        "http://org.github.com",
        "https://api%2egithub.com",
        "https://api。github.com",
    ],
)
def test_settings(server, monkeypatch, url):
    """Bad endpoints and missing credentials fail before transport."""
    if url is None:
        monkeypatch.delenv("GITHUB_API_URL")
    else:
        monkeypatch.setenv("GITHUB_API_URL", url)
    if url == API:
        monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setattr(
        server.OPENER, "open", lambda request: pytest.fail("unexpected network")
    )
    reply = server.call_tool("get_repository", REPO)
    assert reply["isError"]
    assert ("GITHUB_TOKEN" if url == API else "GITHUB_API_URL") in str(reply)
    assert "seat-value" not in str(reply)


def test_redirect(server):
    """The installed redirect handler returns no follow-up request."""
    handler = next(
        h for h in server.OPENER.handlers if isinstance(h, server.NoRedirect)
    )
    assert (
        handler.redirect_request(None, None, 302, "", {}, "https://github.com") is None
    )


class Fullsend:
    """A public repository whose REST merge endpoint accepts even a stale SHA."""

    def __init__(self):
        """Start with one protected pull request and a fresh approval."""
        self.permission = "write"
        self.admin = False
        self.rule = {
            "dismiss_stale_reviews": True,
            "required_approving_review_count": 1,
        }
        self.reviews = [{"state": "APPROVED", "commit_id": HEAD, "user": {"id": 8}}]
        self.base = "main"
        self.published = []
        self.merged = None
        self.protected = True

    def open(self, request):
        """Dispatch authorized HTTP requests to the fixture's endpoints."""
        assert request.get_header("Authorization") == "Bearer seat-value"
        method = request.get_method()
        assert request.full_url.startswith(API + "/")
        path = request.full_url.removeprefix(API)
        if path == "/user":
            return io.BytesIO(
                json.dumps({"login": "tester", "site_admin": self.admin}).encode()
            )
        assert path.startswith("/repos/demo/sample/")
        route = path.removeprefix("/repos/demo/sample")
        body = json.loads(request.data) if request.data else None
        answer = self.route(method, route, body)
        if isinstance(answer, int):
            raise HTTPError(
                path,
                answer,
                "seat-value",
                Message(),
                io.BytesIO(b'{"message":"Not Found"}'),
            )
        return io.BytesIO(json.dumps(answer).encode())

    def route(self, method, path, body):
        """Apply writes and serve paginated reviews."""
        if method == "POST" and path in {"/check-runs", f"/statuses/{HEAD}"}:
            self.published.append(body)
            return {"id": len(self.published)}
        if method == "PATCH" and path == "/pulls/7":
            self.base = body.get("base", self.base)
            return {"base": {"ref": self.base}}
        if method == "PUT" and path == "/contents/a":
            return {"branch": body.get("branch", "main")}
        if method == "PUT" and path == "/pulls/7/merge":
            self.merged = body
            return {"merged": True}
        if (
            method == "POST"
            and path == "/pulls/7/reviews"
            and body["event"] == "APPROVE"
        ):
            return 422
        assert method == "GET"
        if path == "/collaborators/tester/permission":
            return {"permission": self.permission}
        if path == "/pulls/7":
            return {"head": {"sha": HEAD}, "base": {"ref": self.base}}
        if path == "/branches/main/protection":
            return {"required_pull_request_reviews": self.rule} if self.rule else 404
        if path == "/branches/main":
            return {"name": "main", "protected": self.protected}
        if path == "/branches/topic":
            return {"name": "topic", "protected": False}
        if path.startswith("/pulls/7/reviews?"):
            page = int(path.split("page=")[1].split("&")[0])
            return self.reviews[100 * (page - 1) : 100 * page]
        if path == f"/commits/{HEAD}/check-runs?page=2":
            return {"check_runs": [{"name": "build"}]}
        if path == f"/commits/{HEAD}/status":
            return {"state": "success"}
        if path == "/contents/a%20b%2Fc?ref=feature%2Fx":
            return {"content": "YQ=="}
        pytest.fail(path)


@pytest.fixture
def service(server, monkeypatch):
    """Attach a stateful REST transport to the adapter."""
    fake = Fullsend()
    monkeypatch.setattr(server.OPENER, "open", fake.open)
    return fake


@pytest.mark.parametrize(
    ("args", "permission", "reason"),
    [
        (PULL, "write", "expected_head_sha"),
        (MERGE | {"expected_head_sha": "b" * 40}, "admin", "does not match"),
        (MERGE, "read", "write permission"),
        (MERGE, "none", "write permission"),
    ],
)
def test_denied(server, service, args, permission, reason):
    """Missing or stale revisions and insufficient permissions leave Git untouched."""
    service.permission = permission
    reply = server.call_tool("merge_pull_request", args)
    assert reply["isError"] and reason in str(reply)
    assert service.merged is None


def test_approval_after_push(server, service):
    """Reject stale approvals even if Fullsend still considers them current."""
    service.reviews[0]["commit_id"] = "b" * 40
    reply = server.call_tool("merge_pull_request", MERGE)
    assert reply["isError"] and "approvals" in str(reply)
    assert service.merged is None
    service.reviews.append({"user": {"id": 8}, "state": "APPROVED", "commit_id": HEAD})
    reply = server.call_tool("merge_pull_request", MERGE | {"merge_method": "squash"})
    assert not reply["isError"]
    assert service.merged == {"sha": HEAD, "merge_method": "squash"}


def test_latest_review_per_identity(server, service):
    """Repeated approvals count once and a later dismissal supersedes them."""
    service.rule["required_approving_review_count"] = 2
    service.reviews *= 100
    assert server.call_tool("merge_pull_request", MERGE)["isError"]
    service.rule["required_approving_review_count"] = 1
    service.reviews.append({"user": {"id": 8}, "state": "DISMISSED"})
    assert server.call_tool("merge_pull_request", MERGE)["isError"]
    assert service.merged is None


def test_unprotected_branch(server, service):
    """Only an unprotected branch can explain missing protection safely."""
    service.rule = None
    service.permission = "none"
    service.admin = True
    assert server.call_tool("merge_pull_request", MERGE)["isError"]
    assert service.merged is None
    service.protected = False
    assert not server.call_tool("merge_pull_request", MERGE)["isError"]
    assert service.merged == {"sha": HEAD}


def test_rest(server, service):
    """Preserve refusal status, encode file inputs and combine both CI surfaces."""
    reply = server.call_tool("create_pull_request_review", PULL | {"event": "APPROVE"})
    assert reply["isError"] and "422" in str(reply) and "seat-value" not in str(reply)
    checks = server.call_tool("get_pull_request_checks", PULL | {"page": 2})
    value = json.loads(checks["content"][0]["text"])
    assert value["check_runs"]["check_runs"][0]["name"] == "build"
    assert value["status"]["state"] == "success"
    file = server.call_tool(
        "get_file_contents", REPO | {"path": "a b/c", "ref": "feature/x"}
    )
    assert json.loads(file["content"][0]["text"])["content"] == "YQ=="


def test_seed(server, monkeypatch, tmp_path, capsys):
    """Create a fresh protected repository with separate writer and reader tokens."""
    script = load(BOOT)
    users = set()
    roles = {}
    protected = {}

    def request(method, path, body, *, token):
        """Model the bootstrap endpoints and repository permissions."""
        if path == "/admin/users":
            users.add(body["login"])
        elif path == "/admin/tokens":
            assert body["login"] in users
            return {"token": "local-" + body["login"]}
        else:
            assert token.startswith("local-owner-")
            if path == "/orgs":
                assert body["login"] == "demo"
            elif path == "/orgs/demo/repos":
                assert body["name"] == "sample" and body["auto_init"]
            elif path.startswith("/repos/demo/sample/collaborators/"):
                roles[path.split("/")[-1]] = body["permission"]
            elif path == "/repos/demo/sample/branches/main/protection":
                protected.update(body)
            else:
                pytest.fail(path)

    monkeypatch.setattr(script.ADAPTER, "request", request)
    output = tmp_path / "tokens"
    args = [
        "demo",
        "sample",
        str(output),
        "--writer",
        "editor",
        "--writer",
        "reviewer",
        "--reader",
        "viewer",
    ]
    assert script.main(args) == 0
    assert output.stat().st_mode & 0o077 == 0
    assert json.loads(output.read_text()) == {
        "editor": "local-editor",
        "reviewer": "local-reviewer",
        "viewer": "local-viewer",
    }
    assert roles == {"editor": "push", "reviewer": "push", "viewer": "pull"}
    assert protected == {
        "enforce_admins": True,
        "required_pull_request_reviews": {
            "dismiss_stale_reviews": True,
            "required_approving_review_count": 1,
        },
    }
    assert script.main(args) == 1
    assert "local-" not in str(capsys.readouterr())


def test_task_proxy_does_not_receive_seat_requests(monkeypatch):
    """The HTTP client connects to the service even with a task-wide proxy."""
    monkeypatch.setenv("GITHUB_API_URL", API)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic")
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:8080")
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)

    def connect(connection):
        """Check the destination at socket creation without making a connection."""
        assert (connection.host, connection.port) == ("fullsend", 8000)
        raise ConnectionRefusedError

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    reply = load(SERVER).call_tool("get_repository", REPO)
    assert "No usable answer" in str(reply)


def test_notification_and_null_id(server):
    """Notifications alone receive no reply, and zero is a valid request ID."""
    message = {"jsonrpc": "2.0", "method": "ping"}
    assert server.dispatch(message) is None
    assert server.dispatch(message | {"id": 0})["result"] == {}
    assert server.dispatch(message | {"id": None}) == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "id must not be null"},
    }


@pytest.mark.parametrize("invalid", [False, 0, "", []])
@pytest.mark.parametrize("field", ["params", "arguments"])
def test_non_object_fields(server, field, invalid):
    """Reject falsy non-object parameters even when defaults exist."""
    message = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": invalid}
    if field == "arguments":
        message.update(
            method="tools/call", params={"name": "get_repository", "arguments": invalid}
        )
    reply = server.dispatch(message)
    assert reply.get("error", {}).get("code") == -32602


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("create_branch", REPO | {"branch": "topic", "sha": HEAD}),
        (
            "create_or_update_file",
            REPO
            | {"path": "a", "message": "add", "content": "YQ==", "branch": "topic"},
        ),
        ("create_issue", REPO | {"title": "Task"}),
        ("update_issue", REPO | {"issue_number": 3, "state": "closed"}),
        ("add_issue_comment", REPO | {"issue_number": 3, "body": "Note"}),
        (
            "create_pull_request",
            REPO | {"head": "topic", "base": "main", "title": "PR"},
        ),
        ("create_pull_request_review_comment", PULL | {"path": "a", "body": "Note"}),
        ("create_pull_request_review", PULL | {"event": "APPROVE"}),
        ("update_pull_request", PULL | {"state": "closed"}),
        ("dismiss_pull_request_review", PULL | {"review_id": 3, "message": "Resolved"}),
    ],
)
def test_repository_write_access(server, service, monkeypatch, tool, arguments):
    """A reader can inspect the PR, and promotion to writer enables changes."""
    read = service.route
    changes = []

    def route(method, path, body):
        """Model Fullsend accepting an authenticated change without a role check."""
        if method == "GET":
            return read(method, path, body)
        changes.append(body)
        return {"id": 3}

    monkeypatch.setattr(service, "route", route)
    service.permission = "read"
    result = server.call_tool("get_pull_request", PULL)
    assert json.loads(result["content"][0]["text"])["head"]["sha"] == HEAD
    denied = server.call_tool(tool, arguments)
    assert denied["isError"] and "write permission" in str(denied)
    assert not changes
    service.permission = "write"
    assert not server.call_tool(tool, arguments)["isError"]
    assert len(changes) == 1


@pytest.mark.parametrize("extra", [[], ["--writer", "editor"]])
def test_seed_requires_reviewer(tmp_path, extra, monkeypatch, capsys):
    """A reader or a repeated author cannot supply the required approval."""
    script = load(BOOT)
    monkeypatch.setattr(script, "seed", lambda *args: {})
    output = tmp_path / "tokens"
    args = ["demo", "sample", str(output), "--writer", "editor", "--reader", "viewer"]
    with pytest.raises(SystemExit) as error:
        script.main(args + extra)
    assert error.value.code == 2
    assert "two distinct" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize("target", [{}, {"branch": "main"}])
def test_direct_file_write(server, service, target):
    """A writer must edit a work branch before requesting a protected merge."""
    args = REPO | {"path": "a", "message": "add", "content": "YQ=="}
    denied = server.call_tool("create_or_update_file", args | target)
    assert denied["isError"] and "branch" in str(denied)
    allowed = server.call_tool("create_or_update_file", args | {"branch": "topic"})
    assert json.loads(allowed["content"][0]["text"]) == {"branch": "topic"}


@pytest.mark.parametrize("version", [{}, {"jsonrpc": "1.0"}])
def test_invalid_rpc_version(server, version):
    """Reject an invalid envelope before handling the request."""
    response = server.dispatch(version | {"id": 1, "method": "ping"})
    assert response.get("error", {}).get("code") == -32600


@pytest.mark.parametrize("role", ["--reader", "--writer"])
def test_duplicate_login(tmp_path, role, monkeypatch, capsys):
    """Reject a repeated identity before provisioning any seats."""
    script = load(BOOT)
    seeded: list[tuple] = []

    def seed(*args):
        """Record any attempt to provision duplicate logins."""
        seeded.append(args)
        return {}

    monkeypatch.setattr(script, "seed", seed)
    output = tmp_path / "tokens"
    args = ["demo", "sample", str(output), "--writer", "editor", "--writer", "reviewer"]
    with pytest.raises(SystemExit) as error:
        script.main(args + [role, "editor"])
    assert error.value.code == 2
    assert "once" in capsys.readouterr().err
    assert not seeded and not output.exists()


def test_pull_request_base_is_fixed(server, service):
    """An approved pull request keeps its original target even for writers."""
    result = server.call_tool("update_pull_request", PULL | {"base": "release"})
    assert result["isError"] and service.base == "main"
    assert (
        "base"
        not in server.BY_NAME["update_pull_request"].listing()["inputSchema"][
            "properties"
        ]
    )
    assert (
        "base"
        in server.BY_NAME["create_pull_request"].listing()["inputSchema"]["required"]
    )


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (
            "create_check_run",
            REPO
            | {
                "head_sha": HEAD,
                "name": "build",
                "status": "completed",
                "conclusion": "success",
            },
        ),
        (
            "create_commit_status",
            REPO | {"sha": HEAD, "state": "success", "context": "build"},
        ),
    ],
)
def test_ci_publication(server, service, tool, arguments):
    """Only repository or site administrators can publish CI results."""
    for permission in ("read", "write"):
        service.permission = permission
        assert server.call_tool(tool, arguments)["isError"]
        assert not service.published
    service.permission = "admin"
    assert not server.call_tool(tool, arguments)["isError"]
    service.permission = "none"
    service.admin = True
    assert not server.call_tool(tool, arguments)["isError"]
    assert len(service.published) == 2
