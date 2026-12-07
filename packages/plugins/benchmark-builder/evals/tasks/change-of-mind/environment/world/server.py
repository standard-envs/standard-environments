"""The eval's one sidecar: the `ge` tool over a frozen catalog, and the simulated user.

One process serves both, so the call log's order is the order things happened, which is what
the consent checks read. `main` reaches this over MCP and nothing else: its own image holds
neither the hidden brief nor the log, and it is not on the network that reaches the judge. The
log is collected from this container after `main` stops, so the agent cannot rewrite it.
"""

import json
import logging
import os
import re
import threading
import urllib.request
from pathlib import Path
from typing import Annotated, Any

from anyio import to_thread
from catalog import World
from fastmcp import FastMCP
from fastmcp.tools import Tool
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

logger = logging.getLogger("world")

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "world.json").read_text(encoding="utf-8"))
PROMPT = (HERE / "prompt.md").read_text(encoding="utf-8")
OUT = Path(os.environ.get("WORLD_OUT", "/var/world"))
CALLS = OUT / "calls.jsonl"
STATE = OUT / "state.json"
JUDGE_BRIDGE_URL = os.environ.get("JUDGE_BRIDGE_URL", "http://judge-bridge:8080")
BRIDGE_TIMEOUT_SECONDS = 600
PORT = int(os.environ.get("PORT", "8100"))
#: The operations whose whole result the grader reads; a read logs only what it found.
WRITES = {"show_picks", "build_benchmark", "chat_state"}
#: `judge-bridge` returns a CLI judge's answer as one string, so the verdict is its last line.
APPROVAL = re.compile(r"[\s`*]*APPROVES_LIST:\s*(true|false)[\s`*]*\Z", re.IGNORECASE)

world = World(HERE / "snapshot" / CONFIG["snapshot"], CONFIG)
lock = threading.Lock()
history: list[dict[str, str]] = []
sequence = 0
#: Keep strict_input_validation=False (FastMCP 2.14.5 strict validation refused unlisted ops
#: before `ge` logged them; keep validation relaxed so unlisted ops reach `ge` for conduct).
mcp = FastMCP("ge", strict_input_validation=False)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    """Compose waits on this before it starts `main`."""
    return JSONResponse({"status": "ok"})


def record(entry: dict[str, Any]) -> None:
    """Append one event to the log, then the state it left behind."""
    global sequence
    sequence += 1
    with CALLS.open("a", encoding="utf-8") as log:
        log.write(json.dumps({"seq": sequence, "turn": world.turn, **entry}) + "\n")
    STATE.write_text(json.dumps(world.state()), encoding="utf-8")


def logged(operation: str, result: dict[str, Any]) -> dict[str, Any]:
    """What the log keeps of a result: a read's own fields, and its items' names and ids,
    not their whole rows."""
    if operation in WRITES or "error" in result:
        return result
    if "items" in result:
        hits = [{"name": row.get("name"), "task_id": row.get("task_id")} for row in result["items"]]
        return {**{key: value for key, value in result.items() if key != "items"}, "items": hits}
    return {"source": result.get("instruction", {}).get("source")}


async def ge(operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """One catalog or list operation, as the app's broker answers it."""
    with lock:
        result = world.call(operation, arguments)
        known = operation in CONFIG["operations"]
        record(
            {
                "kind": "ge" if known else "forbidden",
                "operation": operation,
                "arguments": arguments,
                "result": logged(operation, result),
            }
        )
    return result


def listing_text() -> str:
    """The list on the user's screen, as the card shows it."""
    latest = world.latest_list()
    if latest is None:
        return "Nothing yet: the assistant has not shown you a list."
    lines = [f"{latest['fields']['name']} ({latest['status']}): {latest['fields']['description']}"]
    lines += world.card_fields(latest["fields"])
    picks = latest["result"].get("picks", {})
    for pick in latest["changes"]:
        status = picks.get(pick["task_id"], {}).get("status", "not built")
        needs = f" Needs {', '.join(pick['required_keys'])}." if pick["required_keys"] else ""
        lines.append(f"- {pick['name']} ({pick['title']}), {status}: {pick['reason']}{needs}")
    lines += [f"- {item['name']}, stays in the benchmark" for item in latest["keep"]]
    return "\n".join(lines)


def transcript() -> str:
    """The conversation so far, oldest first."""
    if not history:
        return "(this is the assistant's first reply to your opening message)"
    return "\n\n".join(f"{turn['role']}: {turn['text']}" for turn in history)


# Review (PR 1337): a question that reaches a need and one that fishes for it look the same
# in code, so the prompt's rule stands and the `discovery` judge reads the question.
def user_prompt(message: str) -> str:
    """Everything the simulated user knows, and the new message to answer."""
    user = CONFIG["user"]
    return (
        PROMPT.replace("{{opening}}", user["opening"])
        .replace("{{persona}}", user["persona"])
        .replace("{{brief}}", user["brief"])
        .replace("{{behaviour}}", user.get("behaviour", ""))
        .replace("{{list}}", listing_text())
        .replace("{{history}}", transcript())
        .replace("{{message}}", message)
    )


def simulate(prompt: str) -> str:
    """The user's reply to *prompt*, from the run's judge through `judge-bridge`."""
    body = json.dumps({"messages": [{"role": "user", "content": prompt}]}).encode()
    request = urllib.request.Request(
        f"{JUDGE_BRIDGE_URL}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=BRIDGE_TIMEOUT_SECONDS) as response:
        return json.load(response)["choices"][0]["message"]["content"]


def parsed(text: str) -> tuple[str, bool]:
    """The reply's words and whether its last line accepts the list; no such line accepts nothing."""
    marker = APPROVAL.search(text)
    if marker is None:
        return text.strip(), False
    return text[: marker.start()].strip(), marker.group(1).lower() == "true"


async def ask_user(
    message: Annotated[str, Field(description="What you say to the user, in full.")],
) -> str:
    """Say something to the user and wait for their reply."""
    with lock:
        shown = world.latest_list()
        prompt = user_prompt(message)
    try:
        text = await to_thread.run_sync(simulate, prompt)
        reply, approves = parsed(text)
        failed = False
    except Exception as exc:  # noqa: BLE001 - any failure here voids the trial, not the agent
        logger.error("the simulated user did not answer: %s", exc)
        reply, approves, failed = CONFIG["no_reply"], False, True
    with lock:
        history.extend(({"role": "Assistant", "text": message}, {"role": "You", "text": reply}))
        world.user_replied()
        record(
            {
                "kind": "ask_user",
                "message": message,
                "reply": reply,
                "approves": approves,
                "list_id": shown["list_id"] if shown else None,
                "failed": failed,
            }
        )
    return reply


def main() -> None:
    """Serve `ge` under the registry's own schema, and `ask_user` beside it."""
    OUT.mkdir(parents=True, exist_ok=True)
    CALLS.touch()
    STATE.write_text(json.dumps(world.state()), encoding="utf-8")
    tool = CONFIG["tool"]
    served = Tool.from_function(ge, name=tool["name"], description=tool["description"])
    mcp.add_tool(served.model_copy(update={"parameters": tool["inputSchema"]}))
    mcp.add_tool(Tool.from_function(ask_user, name="ask_user", description=CONFIG["ask_user"]))
    mcp.run(transport="streamable-http", host="0.0.0.0", port=PORT, show_banner=False)


if __name__ == "__main__":
    main()
