"""Claude Code's session record, as 2.1.322 wrote it on 2026-11-12 through the gateway."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_core.launcher.rollout import ClaudeActivity, parse_claude_session  # noqa: E402
from review_core.launcher.runners import ACTIVITY_READERS, METADATA_PARSERS  # noqa: E402
from review_core.launcher.team import _problems  # noqa: E402

RECORDED = Path(__file__).parent / "fixtures" / "claude-code-2.1.322"
SESSION = "f5baaf77-63af-4f16-a8f2-34b664eca293"


def _run(tmp_path: Path) -> tuple[list[dict], dict[str, str]]:
    """(printed events, environment) of the recorded run, its record where the CLI put it."""
    events = [json.loads(line) for line in (RECORDED / "stdout.jsonl").read_text().splitlines()]
    folder = tmp_path / ".claude" / "projects" / "-runner-work-repo"
    folder.mkdir(parents=True)
    (folder / f"{SESSION}.jsonl").write_text((RECORDED / "session.jsonl").read_text())
    return events, {"HOME": str(tmp_path)}


def test_the_recorded_run_reports_its_model_effort_and_version(tmp_path: Path) -> None:
    """Model and version from the init event, effort from the record's assistant lines."""
    events, env = _run(tmp_path)

    meta = parse_claude_session(events, env)

    assert (meta.model, meta.effort, meta.cli_version) == ("claude-haiku-5-5", "low", "2.1.322")
    assert meta.sandbox == "bypassPermissions" and meta.subagents == ()
    # A team member's file counts only when its record matches what was asked for.
    assert _problems(meta, "claude-haiku-5-5", "low", "2.1.322") == []


def test_the_result_events_tokens_are_counted_in_the_shared_fields(tmp_path: Path) -> None:
    """4 fresh, 20,947 written to cache, 20,847 read from it and 111 out, as the run reported."""
    events, env = _run(tmp_path)

    usage = parse_claude_session(events, env).usage

    assert usage["total"] == {
        "input_tokens": 41798, "cached_input_tokens": 20847, "output_tokens": 111,
        "reasoning_output_tokens": 0, "total_tokens": 41909,
    }  # fmt: skip
    assert usage["sessions"] == {"main": usage["total"]} and usage["allowance"] is None


def test_a_run_whose_record_is_missing_is_incomplete_not_matched(tmp_path: Path) -> None:
    """With no record there is no effort, so the launcher reports the record incomplete."""
    events, _ = _run(tmp_path)

    meta = parse_claude_session(events, {"HOME": str(tmp_path / "elsewhere")})

    assert (meta.model, meta.effort) == ("claude-haiku-5-5", None)
    assert _problems(meta, "claude-haiku-5-5", "low", None) == [
        "effort mismatch: record shows None, asked for 'low'",
        "session record incomplete",
    ]
    assert parse_claude_session([{"type": "assistant"}], {"HOME": str(tmp_path)}) is None


def test_activity_follows_the_session_record(tmp_path: Path) -> None:
    """A run is alive while its record grows; before the init event there is nothing to read."""
    events, env = _run(tmp_path)
    record = tmp_path / ".claude" / "projects" / "-runner-work-repo" / f"{SESSION}.jsonl"

    reader = ClaudeActivity(env)

    assert reader.latest(events) == record.stat().st_mtime
    assert reader.latest([]) is None


def test_the_reader_is_registered_under_one_name() -> None:
    """A runner row names `claude_session` for both its parser and its activity reader."""
    assert METADATA_PARSERS["claude_session"] is parse_claude_session
    assert ACTIVITY_READERS["claude_session"] is ClaudeActivity
