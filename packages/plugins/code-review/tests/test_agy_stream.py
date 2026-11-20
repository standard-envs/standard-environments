"""Antigravity's printed stream, as agy 1.4.2 wrote it on a platform sign-in on 2026-11-12."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_core.ci.comments import _footer  # noqa: E402
from review_core.launcher.rollout import AgyActivity, parse_agy_stream  # noqa: E402
from review_core.launcher.runners import RegistryError, load_registry, row_for  # noqa: E402
from review_core.launcher.team import _problems  # noqa: E402

RECORDED = Path(__file__).parent / "fixtures" / "agy-1.4.2" / "stdout.jsonl"
EVENTS = [json.loads(line) for line in RECORDED.read_text().splitlines()]


def test_the_recorded_run_names_its_model_and_nothing_it_did_not_print(tmp_path: Path) -> None:
    """The model and permission mode are in the stream; the effort and version are not."""
    meta = parse_agy_stream(EVENTS, {"HOME": str(tmp_path)})

    assert (meta.model, meta.effort, meta.cli_version) == ("gemini-3.8-flash", None, None)
    assert meta.sandbox == "always-proceed" and meta.subagents == ()
    assert meta.usage["total"] == {
        "input_tokens": 13837, "cached_input_tokens": 0, "output_tokens": 299,
        "reasoning_output_tokens": 219, "total_tokens": 14136,
    }  # fmt: skip
    assert parse_agy_stream(EVENTS[1:], {"HOME": str(tmp_path)}) is None


def test_a_reviewers_file_counts_on_the_model_alone_for_a_row_that_says_so(tmp_path: Path) -> None:
    """The row names what agy never records; the model is still held to what was asked."""
    row = row_for(load_registry(), "antigravity-cli", "sign_in")
    meta = parse_agy_stream(EVENTS, {"HOME": str(tmp_path)})

    assert (row.name, row.team, row.unrecorded) == ("agy-ci", "separate", ("effort", "cli_version"))
    assert _problems(meta, "gemini-3.8-flash", "medium", None, row.unrecorded) == []
    assert _problems(meta, "gemini-3.9-pro", "medium", None, row.unrecorded) == [
        "model mismatch: record shows 'gemini-3.8-flash', asked for 'gemini-3.9-pro'"
    ]
    # A row that names nothing unrecorded holds a run to all three, as Codex and Claude Code are.
    assert "session record incomplete" in _problems(meta, "gemini-3.8-flash", "medium", None)


def test_antigravity_takes_a_sign_in_only_and_the_model_is_never_waived(tmp_path: Path) -> None:
    """An API-key pick finds no row, and a row may not call its model unrecorded."""
    with pytest.raises(RegistryError, match="antigravity-cli on a api_key pick: none"):
        row_for(load_registry(), "antigravity-cli", "api_key")
    text = RECORDED.parents[2].parent.joinpath("src/review_core/launcher/runners.toml").read_text()
    bad = tmp_path / "runners.toml"
    bad.write_text(text.replace('unrecorded = ["effort", "cli_version"]', 'unrecorded = ["model"]'))
    with pytest.raises(RegistryError, match="unrecorded may name effort and cli_version only"):
        load_registry(bad)


def test_a_run_is_seen_working_once_its_home_holds_a_conversation(tmp_path: Path) -> None:
    """Nothing before agy writes; afterwards the newest file under its `brain` folder."""
    watch = AgyActivity({"HOME": str(tmp_path)})
    assert watch.latest(EVENTS) is None

    log = tmp_path / ".gemini/antigravity-cli/brain/e10047a3/.system_generated/logs"
    log.mkdir(parents=True)
    (log / "transcript_full.jsonl").write_text("{}\n")

    assert watch.latest(EVENTS) == pytest.approx(
        log.joinpath("transcript_full.jsonl").stat().st_mtime
    )


@pytest.mark.parametrize(
    ("runner", "version", "shown"),
    [("codex-ci", "0.161.0", "Codex 0.161.0"), ("claude-ci", "2.1.322", "Claude Code 2.1.322"),
     ("agy-ci", "not recorded", "Antigravity not recorded"), ("codex", "0.161.0", "codex 0.161.0"),
     ("a-tests-row", "1", "CLI 1")],
)  # fmt: skip
def test_the_footer_names_the_cli_that_reviewed(runner: str, version: str, shown: str) -> None:
    """A card row's own name for its CLI, else the command a row starts, else just CLI."""
    envelope = SimpleNamespace(runner=runner, model="m", effort="high", cli_version=version)

    assert _footer(SimpleNamespace(envelope=envelope)) == (
        f"<sub>{runner} · m · effort high · {shown}</sub>"
    )
