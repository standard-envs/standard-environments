import asyncio
import http.server
import json
import os
import shutil
import threading

import pytest
from alert_triage.github import READ_TOOLS, github_server, github_tools
from at_support import DATA

PROBES = DATA / "github"
SERVER = os.environ.get("GITHUB_MCP_SERVER") or shutil.which("github-mcp-server")
needs_server = pytest.mark.skipif(SERVER is None, reason="github-mcp-server is not installed")
WRITE_WORDS = ("add_", "create", "delete", "dismiss", "merge", "push", "update", "write")


def test_the_read_list_names_no_write_tool():
    """The read list names no write tool."""
    assert not [n for n in READ_TOOLS if any(word in n for word in WRITE_WORDS)]


def test_the_server_is_told_its_host_token_and_tools(monkeypatch):
    """The server is told its host token and tools."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    server = github_server(token="t", host="https://github.world", tools=("issue_read",))
    assert server.args == ["stdio"]
    assert server.env == {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "t",
        "GITHUB_HOST": "https://github.world",
        "GITHUB_TOOLS": "issue_read",
    }


def test_the_world_ca_reaches_the_server(monkeypatch):
    """The world ca reaches the server."""
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")
    assert github_server(token="t").env["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"


class _Recorded(http.server.BaseHTTPRequestHandler):
    """Answers the search path with GitHub's recorded body; the server allows http on loopback."""

    seen: list[str] = []

    def do_GET(self):
        """Record the path; send the recorded search body, as 200 on the search path and 404 elsewhere."""
        self.seen.append(self.path)
        body = (PROBES / "search-aikido-52083655.json").read_bytes()
        self.send_response(200 if self.path.startswith("/api/v3/search/issues") else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Keep the server quiet."""
        pass


@pytest.fixture
def recorded_github():
    """Serve the recorded GitHub search on loopback and yield its base URL."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorded)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@needs_server
def test_the_real_server_exposes_only_the_list_and_answers_from_the_host(recorded_github):
    """The real server exposes only the list and answers from the host."""

    async def run():
        """List the real server's tool names and call its pull request search; return both."""
        server = github_server(token="t", host=recorded_github, command=SERVER)
        async with github_tools(server) as tools:
            by_name = {t.name: t for t in tools}
            reply = await by_name["search_pull_requests"].ainvoke(
                {
                    "type": "tool_call",
                    "id": "1",
                    "name": "search_pull_requests",
                    "args": {"query": "52083655", "owner": "o", "repo": "r"},
                }
            )
        return sorted(by_name), reply

    names, reply = asyncio.run(run())
    assert names == sorted(READ_TOOLS)
    found = json.loads(reply.content[0]["text"])
    assert [item["number"] for item in found["items"]] == [1439, 1493]
    assert _Recorded.seen[0].startswith("/api/v3/search/issues")
