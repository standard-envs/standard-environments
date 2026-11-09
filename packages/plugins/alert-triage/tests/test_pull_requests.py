import asyncio
import json

from at_support import DATA
from step_world import step_module

PullRequests = step_module("step.pull_requests").PullRequests

PROBES = DATA / "github-mcp"


class Tool:
    """Answers with a recorded response and keeps the arguments it was called with."""

    def __init__(self, recording: str):
        """Load the recorded response's content and start with no calls."""
        self.content = json.loads((PROBES / recording).read_text())["content"]
        self.calls: list[dict] = []

    async def ainvoke(self, call: dict):
        """Keep the call's arguments and answer with the recorded content."""
        self.calls.append(call["args"])
        return type("ToolMessage", (), {"content": self.content})


def _host(tool_name: str, tool: Tool) -> PullRequests:
    """A `PullRequests` host for the test repository with `tool` as its one tool."""
    return PullRequests({tool_name: tool}, "davidbzyk/deep-alert-triage")


def test_opening_reads_the_url_from_the_recorded_response():
    """Opening reads the url from the recorded response."""
    tool = Tool("create_pull_request.json")
    opening = _host("create_pull_request", tool).open(title="t", head="h", base="main", body="b")
    url = asyncio.run(opening)
    assert url == "https://github.com/davidbzyk/deep-alert-triage/pull/11"
    assert tool.calls[0]["draft"] is False
    assert (tool.calls[0]["owner"], tool.calls[0]["repo"]) == ("davidbzyk", "deep-alert-triage")


def test_a_search_hit_gives_the_open_pull_request():
    """A search hit gives the open pull request."""
    tool = Tool("search_pull_requests.json")
    url = asyncio.run(_host("search_pull_requests", tool).find_open("52083655"))
    assert url.startswith("https://github.com/davidbzyk/general-environments/pull/")
    assert tool.calls[0]["query"] == "is:open 52083655"


def test_no_search_hit_gives_nothing():
    """No search hit gives nothing."""
    tool = Tool("search_pull_requests.json")
    tool.content = [{"type": "text", "text": '{"incomplete_results":false,"items":[]}'}]
    assert asyncio.run(_host("search_pull_requests", tool).find_open("1")) is None


def test_nothing_a_cli_leaked_reaches_github():
    """Nothing a cli leaked reaches github."""
    leaked = "ghp_" + "a1B2c3D4" * 5
    tool = Tool("create_pull_request.json")
    opening = _host("create_pull_request", tool).open(
        title=f"fix {leaked}", head="h", base="main", body=f"gate log: {leaked}"
    )
    asyncio.run(opening)
    assert leaked not in json.dumps(tool.calls[0])
