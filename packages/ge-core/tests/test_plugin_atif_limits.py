"""ATIF processing bounds leave complete native traces available in both runtimes."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core import plugin_atif, plugin_exec, plugin_session
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.pinned_clis import PluginRun, pinned_cli

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the first conversion test that resolves a model name.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401


@pytest.mark.parametrize(
    ("bound", "limit", "payload"),
    [
        ("MAX_ATIF_BYTES", 64, json.dumps({"steps": [{"message": "x" * 100}]})),
        ("MAX_ATIF_DEPTH", 4, "[" * 5 + "0" + "]" * 5),
        ("MAX_ATIF_TOKENS", 10, json.dumps({"steps": list(range(20))})),
    ],
)
def test_masking_rejects_oversized_or_amplifying_json_before_parsing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bound: str,
    limit: int,
    payload: str,
) -> None:
    """Reject byte, depth and token excess before JSON allocates its object tree."""
    source = tmp_path / "trajectory.json"
    source.write_text(payload)
    monkeypatch.setattr(plugin_atif, bound, limit, raising=False)
    target = io.StringIO()
    with pytest.raises(ValueError, match="ATIF"):
        plugin_atif.mask_trajectory(source, target, ())
    assert target.getvalue() == ""


def test_masking_accepts_exact_byte_limit_and_ignores_quoted_delimiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JSON syntax inside an escaped string does not consume depth or node budget."""
    value = {"message": '[{\\"' * 100, "access_token": "opaque-sensitive-value"}
    source = tmp_path / "trajectory.json"
    source.write_text(json.dumps(value))
    monkeypatch.setattr(
        plugin_atif, "MAX_ATIF_BYTES", source.stat().st_size, raising=False
    )
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_DEPTH", 1, raising=False)
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_TOKENS", 10, raising=False)
    target = io.StringIO()
    plugin_atif.mask_trajectory(source, target, ())
    assert json.loads(target.getvalue()) == {
        **value,
        "access_token": "[redacted:keyed-secret]",
    }


def test_masking_bounds_a_source_that_grows_after_descriptor_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A descriptor size check cannot allow an uncapped read when its file grows."""
    source = tmp_path / "trajectory.json"
    source.write_text('{"message":"')
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 64, raising=False)
    real_stat = plugin_atif.os.fstat
    grown = False

    def grow_after_stat(fd: int) -> object:
        """Grow the verified source after returning its initial descriptor metadata."""
        nonlocal grown
        info = real_stat(fd)
        if not grown and info.st_ino == source.stat().st_ino:
            grown = True
            with source.open("a") as outgoing:
                outgoing.write("x" * 100 + '"}')
        return info

    monkeypatch.setattr(plugin_atif.os, "fstat", grow_after_stat)
    with pytest.raises(ValueError, match="ATIF"):
        plugin_atif.mask_trajectory(source, io.StringIO(), ())
    assert grown


def test_conversion_rejects_large_sources_before_entering_harbor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected native source must fit the bounded conversion boundary."""
    from harbor.agents.factory import AgentFactory

    source = tmp_path / "rollout.jsonl"
    source.write_text('{"message":"' + "x" * 100 + '"}\n')
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 64, raising=False)

    def forbidden(*args: object, **kwargs: object) -> None:
        """Fail if an unchecked file reaches Harbor's unbounded parser."""
        pytest.fail("Harbor parsed an oversized source")

    monkeypatch.setattr(AgentFactory, "get_agent_class", forbidden)
    info = source.stat()
    with pytest.raises(ValueError, match="ATIF"):
        plugin_exec.harbor_conversion(
            source,
            (info.st_dev, info.st_ino),
            run=PluginRun(
                skills_dir="",
                argv=(),
                harbor_agent="codex",
                harbor_logs="sessions/run",
            ),
            model="gpt-6-luna",
            scratch=tmp_path,
        )
    assert not list(tmp_path.glob("harbor-*"))


def test_checkpoint_keeps_native_and_failure_status_for_oversized_atif(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conversation retains native evidence and removes refused ATIF output."""
    home = tmp_path / "home"
    source = home / ".codex/sessions/2026/10/18/rollout.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text('{"type":"session_meta","payload":{"id":"example"}}\n' * 10)
    converted = tmp_path / "harbor-output/trajectory.json"
    converted.parent.mkdir()
    converted.write_text(json.dumps({"steps": [{"message": "x" * 100}]}))
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 64, raising=False)
    monkeypatch.setattr(
        plugin_session, "_converter", lambda *args, **kwargs: lambda *args: converted
    )
    kept = tmp_path / "kept"
    artifacts = plugin_session._stage_checkpoint(
        kept, home, tmp_path, "codex", "gpt-6-luna", ()
    )
    assert len(artifacts) == 1
    assert artifacts[0]["format"] == "native"
    assert artifacts[0]["atif_status"] == "failed"
    assert (kept / source.relative_to(home)).read_text() == source.read_text()
    assert not list(kept.rglob("*.atif.json"))
    assert not converted.parent.exists()


async def test_one_shot_keeps_native_and_failure_receipt_for_oversized_atif(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One-shot trace upload preserves complete native text and records ATIF refusal."""
    home, logs = tmp_path / "home", tmp_path / "logs"
    logs.mkdir()
    source = home / ".codex/sessions/2026/10/18/rollout.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text('{"type":"session_meta","payload":{"id":"example"}}\n' * 10)
    converted = tmp_path / "trajectory.json"
    converted.write_text(json.dumps({"steps": [{"message": "x" * 100}]}))
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 64, raising=False)
    info = source.stat()
    run_id = uuid4()
    row = pinned_cli("codex")
    assert row is not None and row.run is not None
    await plugin_exec.store_traces(
        run_id,
        home=home,
        logs=logs,
        globs=row.run.traces,
        material=(),
        store=LocalNamedObjectStore(tmp_path / "bucket"),
        conversions={(info.st_dev, info.st_ino): plugin_exec.Converted(converted)},
    )
    prefix = (
        tmp_path
        / "bucket"
        / plugin_exec.trace_name(run_id, "home/" + str(source.relative_to(home)))
    )
    assert prefix.read_text() == source.read_text()
    status = json.loads(Path(str(prefix) + ".atif-status.json").read_text())
    assert status == {"status": "failed", "error": "AtifLimitExceeded"}


@pytest.mark.parametrize("prefix", ["]\n", '"banner\n'])
def test_malformed_stream_prefix_cannot_hide_later_json_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    """A malformed or banner line cannot hide later JSONL structure from the budget."""
    source = tmp_path / "stream.jsonl"
    source.write_text(prefix + "[" * 5 + "0" + "]" * 5)
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_DEPTH", 4)
    with pytest.raises(ValueError, match="ATIF"):
        plugin_atif.atif_bytes(source)


@pytest.mark.parametrize(
    ("bound", "limit", "extra"),
    [
        ("MAX_ATIF_BYTES", 512, {"content": "x" * 1024}),
        ("MAX_ATIF_DEPTH", 4, {"content": [[[[[0]]]]]}),
        ("MAX_ATIF_TOKENS", 50, {"content": list(range(100))}),
    ],
)
@pytest.mark.parametrize("known_usage", [False, True])
def test_optional_stream_limits_preserve_agy_atif_and_shared_known_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bound: str,
    limit: int,
    extra: dict,
    known_usage: bool,
) -> None:
    """Oversized auxiliary events leave both native ATIFs intact and count their
    shared terminal usage once; without terminal counters usage stays unknown."""
    import sys
    from types import ModuleType

    class NativeAgent:
        """Read the staged native transcript, with no usage when events were omitted."""

        def __init__(self, *, logs_dir, model_name):
            """Retain the supplied log directory and check model selection."""
            assert model_name == "gemini-4-argon"
            self.logs = logs_dir

        def populate_context_post_run(self, context):
            """Convert the staged planner response into a minimal trajectory."""
            assert not (self.logs / "antigravity-stream.jsonl").exists()
            step = json.loads(
                (self.logs / "antigravity-cli.trajectory.jsonl").read_text()
            )
            assert step["type"] == "PLANNER_RESPONSE"
            (self.logs / "trajectory.json").write_text(
                json.dumps({"steps": [{"message": step["content"]}]})
            )
            assert context.n_input_tokens is None

    class Factory:
        """Select the native agent for this fixture's registered agent name."""

        @staticmethod
        def get_agent_class(name):
            """Return only the supported agent class."""
            assert name.value == "antigravity-cli"
            return NativeAgent

    factory = ModuleType("harbor.agents.factory")
    factory.AgentFactory = Factory
    monkeypatch.setitem(sys.modules, factory.__name__, factory)
    row = pinned_cli("antigravity-cli")
    assert row is not None and row.run is not None
    home, logs = tmp_path / "home", tmp_path / "logs"
    logs.mkdir()
    for index in range(2):
        transcript = home / (
            f".gemini/antigravity-cli/brain/thread-{index}/transcript_full.jsonl"
        )
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps(
                {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Finished"}
            )
            + "\n"
        )
    events = logs / "stdout.jsonl"
    terminal = {
        "event": "result",
        "result": {
            "usage": {"input_tokens": 15, "cache_read_tokens": 3, "output_tokens": 2}
        },
    }
    events.write_text(
        json.dumps(extra) + "\n" + (json.dumps(terminal) + "\n" if known_usage else "")
    )
    monkeypatch.setattr(plugin_atif, bound, limit)
    conversion = plugin_exec._conversion(
        row.run, "gemini-4-argon", tmp_path, events=events
    )
    assert conversion is not None
    conversions = plugin_exec.convert_traces(home, logs, row.run.traces, conversion)
    try:
        assert len(conversions) == 2
        stream_info = events.stat()
        for converted in conversions.values():
            assert converted.error is None
            assert converted.trajectory is not None
            trajectory = json.loads(converted.trajectory.read_text())
            assert trajectory["steps"][0]["message"] == "Finished"
            assert converted.usage_source == (stream_info.st_dev, stream_info.st_ino)
        assert plugin_exec.session_usage(conversions) == (
            {"input_tokens": 18, "cached_input_tokens": 3, "output_tokens": 2}
            if known_usage
            else None
        )
    finally:
        for converted in conversions.values():
            if converted.trajectory is not None:
                shutil.rmtree(converted.trajectory.parent)


def test_optional_stream_identity_errors_still_fail_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An optional source failing descriptor verification is not a limit refusal."""
    row = pinned_cli("antigravity-cli")
    assert row is not None and row.run is not None
    source, events = tmp_path / "transcript_full.jsonl", tmp_path / "events.jsonl"
    source.write_text("{}\n")
    events.write_text("{}\n")

    def changed_stream(
        incoming: object, identity: tuple[int, int] | None = None
    ) -> bytes:
        """Reject the auxiliary stream's verified descriptor."""
        raise ValueError("not the file that was checked")

    monkeypatch.setattr(plugin_exec, "atif_bytes_from_stream", changed_stream)
    info = source.stat()
    with pytest.raises(ValueError, match="not the file"):
        plugin_exec.harbor_conversion(
            source,
            (info.st_dev, info.st_ino),
            run=row.run,
            model="gemini-4-argon",
            scratch=tmp_path,
            events=events,
        )
    assert not list(tmp_path.glob("harbor-*"))


@pytest.mark.parametrize("symlink", [False, True])
def test_capped_optional_stream_cannot_reopen_a_replaced_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlink: bool
) -> None:
    """Fallback counters must belong to the checked stream, even after a limit
    refusal gives the child an opportunity to replace its original path."""
    row = pinned_cli("antigravity-cli")
    assert row is not None and row.run is not None
    source = tmp_path / "transcript_full.jsonl"
    source.write_text(
        '{"step_index":0,"type":"PLANNER_RESPONSE","content":"Finished"}\n'
    )
    events, replacement = tmp_path / "events.jsonl", tmp_path / "other.jsonl"
    events.write_text(json.dumps({"content": "x" * 5000}) + "\n")
    replacement.write_text(
        '{"event":"result","result":{"usage":'
        '{"input_tokens":100,"cache_read_tokens":0,"output_tokens":1}}}\n'
    )
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 4096)
    read = plugin_exec.atif_bytes_from_stream

    def replaced_stream(
        incoming: object, identity: tuple[int, int] | None = None
    ) -> bytes:
        """Swap the refused stream before the usage reader can reopen it."""
        try:
            return read(incoming, identity)  # type: ignore[arg-type]
        except plugin_atif.AtifLimitExceeded:
            if symlink:
                events.unlink()
                events.symlink_to(replacement)
            else:
                replacement.replace(events)
            raise

    monkeypatch.setattr(plugin_exec, "atif_bytes_from_stream", replaced_stream)
    info = source.stat()
    with pytest.raises((OSError, ValueError)):
        plugin_exec.harbor_conversion(
            source,
            (info.st_dev, info.st_ino),
            run=row.run,
            model="gemini-4-argon",
            scratch=tmp_path,
            events=events,
        )
    assert not list(tmp_path.glob("harbor-*"))


def test_deep_optional_events_preserve_valid_agy_atif_and_terminal_usage(
    tmp_path: Path,
) -> None:
    """A malformed event exceeding JSON's recursion depth cannot hide the terminal
    usage of a successfully converted native transcript."""
    row = pinned_cli("antigravity-cli")
    assert row is not None and row.run is not None
    source, events = tmp_path / "transcript_full.jsonl", tmp_path / "events.jsonl"
    source.write_text(
        '{"step_index":0,"type":"PLANNER_RESPONSE","content":"Finished"}\n'
    )
    events.write_text(
        "[" * 1500 + "0" + "]" * 1500 + "\n"
        '{"event":"result","result":{"usage":'
        '{"input_tokens":15,"cache_read_tokens":3,"output_tokens":2}}}\n'
    )
    info = source.stat()
    converted = plugin_exec.harbor_conversion(
        source,
        (info.st_dev, info.st_ino),
        run=row.run,
        model="gemini-4-argon",
        scratch=tmp_path,
        events=events,
    )
    try:
        assert converted is not None and converted.trajectory is not None
        assert plugin_exec.session_usage({(info.st_dev, info.st_ino): converted}) == {
            "input_tokens": 18,
            "cached_input_tokens": 3,
            "output_tokens": 2,
        }
    finally:
        if converted is not None and converted.trajectory is not None:
            shutil.rmtree(converted.trajectory.parent)
