"""The Pome Linear catalogue package: its source rules, stdio protocol and adapter."""

import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from harbor.models.task.config import EnvironmentConfig

from ge_api.services.image_spec import load_component
from ge_api.services.mcp_catalog import describe
from ge_cli_core.harness_package import local_files, pack, scan_source, unpack

ROOT = Path(__file__).resolve().parents[3]
SERVER = ROOT / "packages/mcp-servers/pome-linear/server.py"
SEED_RESET = ROOT / "packages/mcp-servers/pome-linear/backing-service/seed_reset.py"
PACKAGE = SERVER.parent
TOOLS = {
    *("list_issues", "get_issue", "save_issue", "list_comments", "save_comment"),
    *("delete_comment", "list_teams", "get_team", "list_users", "get_user"),
    *("list_issue_statuses", "get_issue_status", "list_issue_labels"),
    *("create_issue_label", "list_projects", "get_project", "save_project"),
    *("list_cycles", "search_documentation", "list_documents", "get_document"),
    "save_document",
}
PROJECTS = {"Alpha": "proj_a", "Beta": "proj_b"}


def load(path):
    """Import a package script under a name no other package's script shares."""
    spec = importlib.util.spec_from_file_location(f"pome_linear_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tool_result(value, *, error=False):
    """A tool result in the shape Pome 0.3.3 answers with."""
    content = [{"type": "text", "text": json.dumps(value)}]
    if error:
        return {"content": content, "isError": True}
    return {"content": content, "structuredContent": value, "isError": False}


class Pome:
    """Pome's HTTP side: strict list_issues keys, paging, and per-token scopes."""

    def __init__(self, issues=(), page=2):
        self.issues, self.page, self.requests = list(issues), page, []

    def open(self, request):
        """Answer one urllib request and keep it for the assertions."""
        body: Any = json.loads(request.data) if request.data else None
        self.requests.append((request.full_url, dict(request.header_items()), body))
        if not request.full_url.endswith("/mcp"):
            return io.BytesIO(b'{"ok": true}')
        call = body["params"]
        token = request.get_header("Authorization")
        result = self.call(call["name"], call["arguments"], token)
        answer = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        return io.BytesIO(json.dumps(answer).encode())

    def call(self, name, arguments, token):
        """The tools these tests use, refusing what 0.3.3 refuses."""
        if name == "get_project":
            found = PROJECTS.get(arguments["query"])
            if found is None:
                return tool_result({"message": "Project not found"}, error=True)
            return tool_result({"id": found, "name": arguments["query"]})
        if name == "save_comment" and token.endswith("reader"):
            message = "Missing required Linear scope: comments:create"
            return tool_result({"message": message}, error=True)
        if name == "list_issues":
            known = {"team", "assignee", "state", "limit", "cursor", "query"}
            if unknown := arguments.keys() - known:
                message = f"Unrecognized key: {sorted(unknown)}"
                return tool_result({"message": message}, error=True)
            start = int(arguments.get("cursor", 0))
            value: dict[str, Any] = {"issues": self.issues[start : start + self.page]}
            if start + self.page < len(self.issues):
                value["cursor"] = str(start + self.page)
            return tool_result(value)
        return tool_result({"ok": True})

    def sent(self, name):
        """The arguments of each call made to one tool."""
        calls = [body["params"] for _url, _headers, body in self.requests]
        return [call["arguments"] for call in calls if call["name"] == name]


@pytest.fixture
def server(monkeypatch):
    """The adapter, set up for one identity on a local service."""
    monkeypatch.setenv("POME_LINEAR_URL", "http://pome-linear:3337/")
    monkeypatch.setenv("POME_LINEAR_TOKEN", "writer")
    return load(SERVER)


def call(server, name, arguments):
    """One tools/call through the adapter's dispatcher."""
    params = {"name": name, "arguments": arguments}
    request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    answer = server.dispatch(request)
    assert answer["id"] == 7
    return answer["result"]


def message(result):
    """The text of a refused tool call."""
    assert result["isError"] is True
    return result["content"][0]["text"]


def mixed_issues():
    """Five issues, three of them in project Alpha, spread over upstream pages."""
    projects = ["proj_a", "proj_b", None, "proj_a", "proj_a"]
    return [{"id": f"i{n}", "projectId": p} for n, p in enumerate(projects, 1)]


def test_list_issues_project_filter_pages_and_limits(server, monkeypatch):
    """The filter reads every upstream page, then applies the limit and cursor."""
    pome = Pome(mixed_issues())
    monkeypatch.setattr(server, "OPENER", pome)

    filters = {"team": "ENG", "assignee": "me", "state": "Todo", "query": "task"}
    arguments = {"project": "Alpha", "limit": 2} | filters
    first = call(server, "list_issues", arguments)["structuredContent"]
    assert [issue["id"] for issue in first["issues"]] == ["i1", "i4"]
    rest = call(server, "list_issues", arguments | {"cursor": first["cursor"]})
    assert rest["structuredContent"] == {
        "issues": [{"id": "i5", "projectId": "proj_a"}]
    }
    assert json.loads(rest["content"][0]["text"]) == rest["structuredContent"]

    sent = pome.sent("list_issues")
    assert [args.keys() - {"limit", "cursor"} for args in sent] == [set(filters)] * 4
    assert all(args.items() >= filters.items() for args in sent)


@pytest.mark.parametrize("upstream", [1, 2, 3, 5])
@pytest.mark.parametrize("limit", [1, 2, 3])
def test_project_filter_goes_on_from_the_page_it_stopped_in(
    server, monkeypatch, upstream, limit
):
    """Each match comes once, and a later call never rereads an earlier page."""
    pome = Pome(mixed_issues(), upstream)
    monkeypatch.setattr(server, "OPENER", pome)
    seen, arguments, stopped = [], {"project": "Alpha", "limit": limit}, 0
    while True:
        pome.requests.clear()
        value = call(server, "list_issues", arguments)["structuredContent"]
        starts = [int(a.get("cursor", 0)) for a in pome.sent("list_issues")]
        assert starts[0] == stopped
        stopped = starts[-1]
        seen += [issue["id"] for issue in value["issues"]]
        if "cursor" not in value:
            break
        assert len(value["issues"]) == limit
        arguments["cursor"] = value["cursor"]
    assert seen == ["i1", "i4", "i5"]


def test_list_issues_without_project_is_forwarded_unchanged(server, monkeypatch):
    """A plain list keeps Pome's own arguments, paging and cursor."""
    pome = Pome(mixed_issues())
    monkeypatch.setattr(server, "OPENER", pome)
    result = call(server, "list_issues", {"state": "Todo", "cursor": "2"})
    assert pome.sent("list_issues") == [{"state": "Todo", "cursor": "2"}]
    assert [i["id"] for i in result["structuredContent"]["issues"]] == ["i3", "i4"]


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"project": "Missing"}, "Project not found"),
        ({"project": "Alpha", "label": "bug"}, "Unrecognized key"),
        ({"project": "Alpha", "limit": 0}, "limit"),
        ({"project": "Alpha", "limit": 251}, "limit"),
        ({"project": "Alpha", "limit": True}, "limit"),
        ({"project": "Alpha", "limit": 1.5}, "limit"),
        ({"project": "Alpha", "cursor": "2"}, "cursor"),
        ({"project": "Alpha", "cursor": "project:-1:"}, "cursor"),
        ({"project": "Alpha", "cursor": f"project:{'9' * 5000}:"}, "cursor"),
    ],
)
def test_project_filter_reports_bad_arguments(server, monkeypatch, extra, expected):
    """A bad project, filter, limit or cursor is a tool error, not an empty list."""
    monkeypatch.setattr(server, "OPENER", Pome(mixed_issues()))
    assert expected in message(call(server, "list_issues", extra))


def test_each_identity_sends_its_own_token_and_scope_denials_reach_it(
    server, monkeypatch
):
    """Each seat's token goes out, and a read-only seat sees Pome's own denial."""
    pome = Pome()
    monkeypatch.setattr(server, "OPENER", pome)
    comment = {"issueId": "ENG-1", "body": "Started"}
    assert call(server, "save_comment", comment)["isError"] is False
    monkeypatch.setenv("POME_LINEAR_TOKEN", "reader")
    assert "comments:create" in message(call(server, "save_comment", comment))
    assert call(server, "get_issue", {"id": "ENG-1"})["isError"] is False
    tokens = [headers["Authorization"] for _url, headers, _body in pome.requests]
    assert tokens == ["Bearer writer", "Bearer reader", "Bearer reader"]
    assert {url for url, _h, _b in pome.requests} == {"http://pome-linear:3337/mcp"}


def test_project_filter_takes_a_whole_number_sent_as_a_float(server, monkeypatch):
    """Pome takes 1.0 as a limit, so the filtered list does too."""
    monkeypatch.setattr(server, "OPENER", Pome(mixed_issues()))
    result = call(server, "list_issues", {"project": "Alpha", "limit": 1.0})
    assert [i["id"] for i in result["structuredContent"]["issues"]] == ["i1"]


def test_an_unexpected_reply_is_a_tool_error_not_a_dead_server(server, monkeypatch):
    """A service that is not Pome 0.3.3 fails the call, and the next one still runs."""
    pome = Pome([{"id": "i1"}])
    monkeypatch.setattr(server, "OPENER", pome)
    assert "unexpected" in message(call(server, "list_issues", {"project": "Alpha"}))
    assert call(server, "list_teams", {})["isError"] is False


@pytest.mark.parametrize("missing", ["POME_LINEAR_URL", "POME_LINEAR_TOKEN"])
def test_missing_setting_is_named_without_the_other_value(server, monkeypatch, missing):
    """A call without a setting names it and sends nothing."""
    monkeypatch.setenv("POME_LINEAR_URL", "http://private-host:3337")
    monkeypatch.setenv("POME_LINEAR_TOKEN", "private-value")
    monkeypatch.delenv(missing)
    pome = Pome()
    monkeypatch.setattr(server, "OPENER", pome)
    text = message(call(server, "list_teams", {}))
    assert text == f"Missing required environment variable: {missing}"
    assert pome.requests == []


def test_token_no_header_can_carry_is_refused_without_printing_it(server, monkeypatch):
    """A token with a newline is refused before http.client can print it."""
    monkeypatch.setenv("POME_LINEAR_TOKEN", "private-value\n")
    text = message(call(server, "list_teams", {}))
    assert "POME_LINEAR_TOKEN" in text and "private-value" not in text


@pytest.mark.parametrize(
    "url",
    [
        "https://linear.app",
        "https://api.linear.app/graphql",
        "https://MCP.Linear.App.",
        "https://api.linear%2Eapp",
        "http://mcp.linear\uff0eapp:3337",
        "http://private-value@pome-linear:3337",
        "ftp://pome-linear:3337",
        "pome-linear:3337",
        "http://pome-linear:port",
    ],
)
def test_production_and_unusable_urls_are_refused(server, monkeypatch, url):
    """Production Linear and malformed URLs are refused before any request."""
    monkeypatch.setenv("POME_LINEAR_URL", url)
    pome = Pome()
    monkeypatch.setattr(server, "OPENER", pome)
    text = message(call(server, "list_teams", {}))
    assert "POME_LINEAR_URL" in text and "private-value" not in text
    assert pome.requests == []


def test_a_lookalike_host_is_not_production(server, monkeypatch):
    """Only linear.app and its subdomains are blocked."""
    monkeypatch.setenv("POME_LINEAR_URL", "http://notlinear.app:3337")
    monkeypatch.setattr(server, "OPENER", Pome())
    assert call(server, "list_teams", {})["isError"] is False


def test_no_redirect_or_proxy_takes_the_token_off_the_service(server, monkeypatch):
    """A real redirect is reported, and a proxy in the environment is not used."""
    seen = []

    class Redirect(BaseHTTPRequestHandler):
        """Sends every request on to another path of the same local server."""

        def do_POST(self):
            """Redirect, and keep the path asked for."""
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def do_GET(self):
            """Redirect a followed request too."""
            self.do_POST()

        def log_message(self, *_args):
            """Keep the test's output quiet."""

    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    server = load(SERVER)
    with HTTPServer(("127.0.0.1", 0), Redirect) as listener:
        threading.Thread(target=listener.serve_forever, daemon=True).start()
        monkeypatch.setenv(
            "POME_LINEAR_URL", f"http://127.0.0.1:{listener.server_port}"
        )
        text = message(call(server, "list_teams", {}))
        listener.shutdown()
    assert "302" in text and seen == ["/mcp"]


def test_stdio_lists_every_tool_offline_with_no_settings():
    """The launched server answers the handshake and tool list without a service."""
    requests: list[dict[str, Any]] = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "list_teams"}},
        {"id": 4, "method": "tools/call", "params": {"name": "nope"}},
        {"id": 5, "method": "resources/list"},
    ]
    lines = [json.dumps({"jsonrpc": "2.0", **request}) for request in requests]
    environment = {k: v for k, v in os.environ.items() if not k.startswith("POME_")}
    run = subprocess.run(
        [sys.executable, "-u", "server.py"],
        cwd=PACKAGE,
        env=environment,
        input="\n".join([*lines, "{not json"]) + "\n",
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    answers = [json.loads(line) for line in run.stdout.splitlines()]
    assert [answer["id"] for answer in answers] == [1, 2, 3, 4, 5, None]
    assert answers[0]["result"]["protocolVersion"] == "2025-03-26"
    listed = {
        tool["name"]: tool["inputSchema"] for tool in answers[1]["result"]["tools"]
    }
    assert listed.keys() == TOOLS
    assert "project" in listed["list_issues"]["properties"]
    assert listed["save_comment"]["required"] == ["body"]
    assert "POME_LINEAR_" in message(answers[2]["result"])
    codes = [answer["error"]["code"] for answer in answers[3:]]
    assert codes == [-32602, -32601, -32700]


ABSENT = object()


@pytest.mark.parametrize("field", ["params", "arguments"])
@pytest.mark.parametrize(
    ("value", "accepted"),
    [(ABSENT, True), (None, True), ({}, True)]
    + [(wrong, False) for wrong in ([], False, "", 0, [1], "x")],
)
def test_absent_or_null_is_empty_and_a_wrong_type_is_refused(
    server, monkeypatch, field, value, accepted
):
    """Only a missing or null object field means empty, as Pome reads arguments."""
    pome = Pome()
    monkeypatch.setattr(server, "OPENER", pome)
    given = {} if value is ABSENT else {field: value}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", **given}
    if field == "arguments":
        params = {"name": "list_teams", **given}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    answer = server.dispatch(request)
    if accepted:
        assert "result" in answer
        assert pome.sent("list_teams") == ([{}] if field == "arguments" else [])
    else:
        assert answer["error"]["code"] == -32602
        assert pome.requests == []


def test_a_null_id_is_an_invalid_request_and_an_absent_one_a_notification(server):
    """A caller that sent an id of null is told so instead of waiting."""
    request = {"jsonrpc": "2.0", "method": "tools/list"}
    assert server.dispatch(request) is None
    assert server.dispatch(request | {"id": None})["error"]["code"] == -32600
    assert "result" in server.dispatch(request | {"id": 0})


def test_package_passes_the_catalogue_scan_and_describes_itself():
    """The push path accepts the folder and ingest reads its tools and licence."""
    files = local_files(PACKAGE)
    assert {"LICENSE", ".env.example", "README.md", "component.toml"} <= files.keys()
    scan_source(files)
    assert files["LICENSE"] == (ROOT / "cli/LICENSE").read_bytes()
    assert unpack(pack(files)) == files
    described = describe(files)
    assert set(described.tool_names) == TOOLS
    assert described.license == "Apache-2.0"
    assert "Linear" in (described.description or "")


def test_a_push_leaves_out_the_secret_pome_saves(tmp_path):
    """Pome writes its signing secret beside the service, where a push collects."""
    copy = tmp_path / "pome-linear"
    shutil.copytree(PACKAGE, copy)
    saved = copy / "backing-service/.pome-data/linear/secret"
    saved.parent.mkdir(parents=True)
    saved.write_text("saved\n")
    assert local_files(copy) == local_files(PACKAGE)


def test_launch_files_are_valid_and_hold_no_values():
    """The descriptor and the Harbor example parse, and the env example is blank."""
    component = load_component(PACKAGE)
    service = PACKAGE / "backing-service"
    declared = json.loads((service / "package.json").read_text())["dependencies"]
    locked = json.loads((service / "package-lock.json").read_text())["packages"]
    assert locked[""]["dependencies"] == declared == {"@pome-sh/twin-linear": "0.3.3"}
    assert component["run"] == "python3 -u server.py"
    assert component["install"] == component["system_packages"] == []
    assert "env" not in component
    for line in (PACKAGE / ".env.example").read_text().splitlines():
        assert line.startswith("#") or line.endswith("=")

    example = tomllib.loads((PACKAGE / "harbor.example.toml").read_text())
    config = EnvironmentConfig.model_validate(example["environment"])
    transports = {entry.transport for entry in config.mcp_servers}
    assert transports == {"stdio", "streamable-http"}
    # The launcher every composed image has, and the name it files this package under.
    verbs = json.loads((ROOT / "images/minimal/ge-contract.json").read_text())["verbs"]
    stdio = next(s for s in config.mcp_servers if s.transport == "stdio")
    assert (stdio.command, stdio.args) == (verbs["mcp"], [component["name"]])


def test_package_names_no_workflow_path_ticket_or_commit():
    """Nothing in the archive ties it to one workflow."""
    forbidden = re.compile(r"\bSTA-\d+\b|/(workspace|home|Users)/|\b[0-9a-f]{40}\b")
    files = local_files(PACKAGE)
    assert "server.py" in files
    for name, content in files.items():
        assert not forbidden.search(content.decode()), name


def test_seed_reset_restores_a_board_and_reads_state(monkeypatch, tmp_path, capsys):
    """Seeding is one admin call, which Pome undoes if it refuses the seed."""
    monkeypatch.setenv("POME_LINEAR_URL", "http://pome-linear:3337")
    monkeypatch.setenv("TWIN_ADMIN_TOKEN", "admin")
    monkeypatch.setenv("POME_LINEAR_TOKEN", "grader")
    script, pome = load(SEED_RESET), Pome()
    monkeypatch.setattr(script.ADAPTER, "OPENER", pome)
    seed = {"strictScopes": True, "tokens": [{"token": "reader", "scopes": ["read"]}]}
    path = tmp_path / "seed.json"
    path.write_text(json.dumps(seed))

    assert script.main(["seed", str(path)]) == 0
    assert script.main(["state"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"ok": True}
    base = "http://pome-linear:3337"
    sent = [(url.removeprefix(base), body) for url, _headers, body in pome.requests]
    assert sent == [("/admin/seed", seed), ("/_pome/state", None)]
    headers = [headers for _url, headers, _body in pome.requests]
    assert [h.get("X-admin-token") for h in headers] == ["admin", None]
    assert headers[1]["Authorization"] == "Bearer grader"


def test_seed_reset_reads_the_seed_before_it_clears_anything(
    monkeypatch, tmp_path, capsys
):
    """A broken seed file leaves the service as it was."""
    monkeypatch.setenv("POME_LINEAR_URL", "http://pome-linear:3337")
    script, pome = load(SEED_RESET), Pome()
    monkeypatch.setattr(script.ADAPTER, "OPENER", pome)
    (tmp_path / "seed.json").write_text("{broken")
    assert script.main(["seed", str(tmp_path / "seed.json")]) == 1
    assert pome.requests == []
    assert "seed.json" in capsys.readouterr().err
