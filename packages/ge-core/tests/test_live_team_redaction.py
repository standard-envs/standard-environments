"""Live VM redaction across writes, restarts and phase changes."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from ge_cli_core.scrubber import Scrubber
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.vm import VmLivePublication
from ge_core.live_relay import LiveRelayReader
from ge_core.live_trajectory import read_steps

pytestmark = pytest.mark.usefixtures("private_umask")


@pytest.mark.parametrize("verifier", [False, True])
@pytest.mark.parametrize("restart", [False, True])
async def test_partial_secret_stays_behind_the_live_cursor(
    tmp_path: Path, verifier: bool, restart: bool
) -> None:
    """No event or durable step may publish a role token split across two writes."""
    job_id = uuid4()
    output = tmp_path / "out"
    trial = output / "task__trial"
    transcript = trial / (
        "verifier/test-stdout.txt" if verifier else "agent/terminus-2.txt"
    )
    transcript.parent.mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"agent": {"name": "terminus-2"}}))
    store = LocalNamedObjectStore(tmp_path / "bucket")
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")
    start, end = "opaque-9abc3", "private-5def8"

    def publisher() -> VmLivePublication:
        """Start a VM publisher with the same private grant after a restart."""
        return VmLivePublication(
            store,
            job_id=job_id,
            phase="agent",
            output_dir=output,
            harbor_log=None,
            scrub=Scrubber([start + end]),
            poll_seconds=1,
        )

    publication = publisher()
    transcript.write_text("safe λ " + start)
    await publication.tick()
    await publication.tick()
    first, _ = await reader.steps(trial.name, after_sequence=0, after_step=0)
    assert "safe λ " in str(first)
    assert start not in str(first) + str(list(read_steps(trial)))
    if restart:
        publication = publisher()
    with transcript.open("a") as stream:
        stream.write(end + " end")
    await publication.finish()
    steps, _ = await reader.steps(trial.name, after_sequence=0, after_step=0)
    messages = "".join(step["message"] for step in steps)
    assert messages.endswith("safe λ [redacted:credential] end")
    assert end not in str(list(read_steps(trial)))


def test_verifier_handoff_flushes_innocent_secret_prefix(tmp_path: Path) -> None:
    """An ordinary line ending like the start of a key precedes the verifier."""
    from ge_core.live.publisher import LiveTrialPublisher

    trial = tmp_path / "task__trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "agent/terminus-2.txt").write_text("log entry for abc")
    publisher = LiveTrialPublisher()
    job_id = uuid4()
    scrub = Scrubber(["abc-synthetic-secret-98922"])

    def drain() -> None:
        """Consume both sources until the next event."""
        publisher.drain(trial, job_id=job_id, agent_name="terminus-2", scrub=scrub)

    drain()
    assert [step["message"] for step in read_steps(trial)] == ["log entry for "]
    (trial / "verifier").mkdir()
    (trial / "verifier/test-stdout.txt").write_text("grade")
    drain()
    assert [step["message"] for step in read_steps(trial)] == [
        "log entry for ",
        "abc",
        "Verifier started.",
        "grade",
    ]
