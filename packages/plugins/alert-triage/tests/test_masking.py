from alert_triage.masking import MaskToolResults
from langchain_core.messages import ToolMessage
from langgraph.types import Command

SECRET = "ghp_" + "a1B2c3D4" * 5


def test_a_tool_message_inside_a_command_is_masked():
    """A tool message inside a command is masked."""
    command = Command(update={"messages": [ToolMessage(content=SECRET, tool_call_id="t")]})
    masked = MaskToolResults().wrap_tool_call(None, lambda request: command)  # type: ignore[arg-type]
    assert isinstance(masked, Command)
    assert masked.update["messages"][0].content == "[redacted:github-token]"


def test_a_list_valued_secret_key_is_masked_whole():
    """A list valued secret key is masked whole."""
    from alert_triage.redact import redact_json

    assert redact_json({"password": ["opaque-credential"], "api_key": {"value": "x"}}) == {
        "password": "[redacted:keyed]",
        "api_key": "[redacted:keyed]",
    }
