"""The shipped builder plugin loads alone and offers only what it should."""

import shutil
from pathlib import Path

from ge_core.conversation_tools import OPERATIONS, tool_spec
from ge_core.run_plugins import plugin, plugins_root

#: What the agent must never be able to do, as a word in an operation's name.
FORBIDDEN = ("launch", "run", "publish", "share", "delete", "approve")


def _found(tmp_path):
    """The plugin as an image holds it: its own folder and nothing beside it."""
    source = Path(__file__).resolve().parents[1]
    shutil.copytree(source, tmp_path / "benchmark-builder")
    return plugin("benchmark-builder", tmp_path)


def test_the_package_loads_without_other_plugins(tmp_path):
    """A chat needs its skill and operations and no run contract."""
    found = _found(tmp_path)

    assert found.manifest.conversational is True
    assert found.manifest.conversation.evidence is False
    assert found.skill_entry.is_file()


def test_it_lists_only_catalog_and_build_operations(tmp_path):
    """Every row is registered, served by the builder path, and none can run a task."""
    operations = _found(tmp_path).manifest.conversation.operations

    assert {OPERATIONS[name].handler for name in operations} == {"builder"}
    assert not [name for name in operations for word in FORBIDDEN if word in name.split("_")]


def test_the_agent_sees_one_tool_naming_every_operation(tmp_path):
    """The description is the model's only documentation of the arguments."""
    conversation = _found(tmp_path).manifest.conversation

    spec = tool_spec(conversation)

    assert [tool["name"] for tool in spec] == ["ge"]
    for name in conversation.operations:
        assert name in spec[0]["description"]


def test_the_skill_names_nothing_it_would_have_to_keep_current(tmp_path):
    """No benchmark, harness or sibling plugin: those are data the tools return."""
    found = _found(tmp_path)
    text = found.skill_entry.read_text().lower()
    text += found.manifest.conversation.tool_description.lower()
    siblings = [path.name for path in plugins_root().iterdir() if path.is_dir()]
    siblings.remove("benchmark-builder")
    names = ["codex", "claude", "antigravity", "agy", "gemini", *siblings]

    assert [name for name in names if name in text] == []


def test_the_skill_does_not_name_a_channel_for_asking(tmp_path):
    """A harness's way of reaching the user stays out, so evals can supply their own."""
    assert "ask_user" not in _found(tmp_path).skill_entry.read_text()
