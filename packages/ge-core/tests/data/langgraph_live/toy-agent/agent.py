"""A toy deep agent: one tool, one subagent, the model chosen at run time."""

from pathlib import Path

from deepagents import create_deep_agent
from langchain.chat_models import init_chat_model
from langchain_core.tools import tool

ADVISORIES = {"toypkg": {"advisory": "TOY-2026-0001", "fixed": "2.4.1"}}


@tool
def lookup_advisory(package: str) -> str:
    """Return the advisory id and fixed version for a package."""
    found = ADVISORIES.get(package)
    if found is None:
        return f"{package}: no advisory"
    return f"{package}: {found['advisory']}, fixed in {found['fixed']}"


@tool
def write_answer(text: str) -> str:
    """Write the final answer to answer.txt beside the run's report."""
    Path("answer.txt").write_text(text.strip() + "\n")
    return "written"


def make_graph(config):
    """The graph for one run: the runner passes the model alias in `configurable`."""
    configurable = config["configurable"]
    model = init_chat_model(
        configurable["model"], **configurable.get("model_kwargs", {})
    )
    return create_deep_agent(
        model=model,
        tools=[write_answer],
        system_prompt="Delegate lookups to the researcher, then record the answer.",
        subagents=[
            {
                "name": "researcher",
                "description": "Looks up a package's advisory and fixed version.",
                "system_prompt": "Use lookup_advisory and report the fixed version.",
                "tools": [lookup_advisory],
            }
        ],
    )
