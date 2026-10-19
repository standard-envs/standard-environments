"""Native usage restore and bounded ATIF masking do not load plugin execution."""

from __future__ import annotations

import builtins
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


def test_agy_usage_restore_does_not_import_plugin_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restoring native counters uses the shared reader without the one-shot runtime."""
    from ge_core.agy_conversation import AgyConversation

    stream = tmp_path / ".gemini/antigravity-cli/stream.jsonl"
    stream.parent.mkdir(parents=True)
    stream.write_text(
        json.dumps({"event": "result", "result": {"usage": {"input_tokens": 17}}})
        + "\n"
    )
    real_import = builtins.__import__

    def without_execution(name: str, *args: Any, **kwargs: Any) -> Any:
        """Refuse the execution entrypoint even when test collection loaded it."""
        if name == "ge_core.plugin_exec":
            raise ImportError("native usage restore imported plugin execution")
        return real_import(name, *args, **kwargs)

    async def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Reject tool execution during configuration."""
        pytest.fail("configuration called a tool")

    monkeypatch.setattr(builtins, "__import__", without_execution)
    harness = AgyConversation([], tool, cwd=str(tmp_path))
    harness._configure("Restore the retained session.")
    assert harness.native_usage == {"input_tokens": 17}


def test_atif_masking_does_not_load_plugin_execution(tmp_path: Path) -> None:
    """The focused ATIF module masks structured credentials in a fresh process."""
    source = tmp_path / "trajectory.json"
    source.write_text(json.dumps({"access_token": "opaque-sensitive-value"}))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import io, sys; from pathlib import Path; "
            "sys.modules['ge_core.plugin_exec'] = None; "
            "from ge_core.plugin_atif import mask_trajectory; "
            "target = io.StringIO(); "
            "mask_trajectory(Path(sys.argv[1]), target, ()); "
            "print(target.getvalue())",
            str(source),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == {"access_token": "[redacted:keyed-secret]"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1234567\n", ["1234567\n"]),
        ("12345678", ["12345678"]),
        ("12345678\nshort\n", ["short\n"]),
        ("x" * 30 + "\nshort\n", ["short\n"]),
    ],
)
def test_shared_event_reader_preserves_line_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    expected: list[str],
) -> None:
    """A terminal exact-limit line survives while oversized lines drain and skip."""
    from ge_core import native_trace

    monkeypatch.setattr(native_trace, "MAX_EVENT_LINE", 8)
    stream = tmp_path / "stream.jsonl"
    stream.write_text(text)
    assert list(native_trace.event_lines(stream)) == expected
