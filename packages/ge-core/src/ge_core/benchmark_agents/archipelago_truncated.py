from typing import Any

from ge_core.benchmark_agents.archipelago_loop import ArchipelagoLoopAgent


def truncate_output(content: str, max_lines: int = 200, max_chars: int = 32768) -> str:
    """Truncate a tool text block with Archipelago's line-first policy."""
    if not content:
        return content
    lines = content.split("\n")
    total_lines = len(lines)
    if total_lines > max_lines:
        truncated = "\n".join(lines[:max_lines])
        if len(truncated) > max_chars:
            truncated = truncated[:max_chars]
            kept_lines = truncated.count("\n") + 1
            hidden_lines = total_lines - kept_lines
        else:
            hidden_lines = total_lines - max_lines
        return truncated + f"\n... (truncated {hidden_lines} lines) ..."
    if len(content) > max_chars:
        truncated = content[:max_chars]
        kept_lines = truncated.count("\n") + 1
        hidden_lines = total_lines - kept_lines
        if hidden_lines > 0:
            suffix = f"\n... (truncated {hidden_lines} lines) ..."
        else:
            hidden_chars = len(content) - len(truncated)
            suffix = f"\n... (truncated {hidden_chars} chars) ..."
        return truncated + suffix
    return content


class ArchipelagoTruncatedToolsAgent(ArchipelagoLoopAgent):
    """Loop policy that bounds each tool-result text block."""

    CONFIG_DEFAULTS = {
        **ArchipelagoLoopAgent.CONFIG_DEFAULTS,
        "max_output_lines": 200,
        "max_output_chars": 32768,
    }
    POSITIVE_INTEGER_CONFIGS = {
        *ArchipelagoLoopAgent.POSITIVE_INTEGER_CONFIGS,
        "max_output_lines",
        "max_output_chars",
    }

    @staticmethod
    def name() -> str:
        return "archipelago-loop-truncated-tools"

    @property
    def max_output_lines(self) -> int:
        return int(self.agent_config_values["max_output_lines"])

    @property
    def max_output_chars(self) -> int:
        return int(self.agent_config_values["max_output_chars"])

    def _transform_tool_message(self, message: dict[str, Any]) -> dict[str, Any]:
        transformed = {**message}
        content = message.get("content")
        if isinstance(content, str):
            transformed["content"] = truncate_output(
                content, self.max_output_lines, self.max_output_chars
            )
        elif isinstance(content, list):
            transformed["content"] = [
                {
                    **part,
                    "text": truncate_output(
                        part["text"], self.max_output_lines, self.max_output_chars
                    ),
                }
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                else part
                for part in content
            ]
        return transformed
