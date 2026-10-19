"""ATIF processing bounds leave complete native traces available in both runtimes."""

from __future__ import annotations

import io
import json
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core import plugin_atif, plugin_exec, plugin_session
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.pinned_clis import PluginRun, pinned_cli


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


@pytest.mark.parametrize("auxiliary", [False, True])
def test_conversion_rejects_large_sources_before_entering_harbor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auxiliary: bool
) -> None:
    """Native and auxiliary event sources share the same bounded conversion boundary."""
    from harbor.agents.factory import AgentFactory

    source = tmp_path / "rollout.jsonl"
    source.write_text("{}\n" if auxiliary else '{"message":"' + "x" * 100 + '"}\n')
    events = tmp_path / "events.jsonl"
    events.write_text('{"message":"' + "x" * 100 + '"}\n')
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
                harbor_stream="stream.jsonl" if auxiliary else None,
            ),
            model="gpt-6-luna",
            scratch=tmp_path,
            events=events if auxiliary else None,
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
