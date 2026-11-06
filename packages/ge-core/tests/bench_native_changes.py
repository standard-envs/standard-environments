"""Compare preserved baseline and native idle loops on identical fresh fixtures."""

import argparse
import asyncio
import json
import os
import platform
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import ge_core.live.native_tail as native_tail
import ge_core.live.publisher as live_publisher
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.vm import VmLivePublication
from ge_core.live_relay import LiveRelayReader

ROOT = Path(__file__).resolve().parents[3]
PARSER = argparse.ArgumentParser(description=__doc__)
PARSER.add_argument("--baseline", required=True)
BASE = PARSER.parse_args().baseline


def original(path, symbol):
    """Load the unchanged baseline owner while retaining the same installed imports."""
    source = subprocess.check_output(["git", "show", f"{BASE}:{path}"], text=True)
    namespace = {"__name__": "baseline_probe", "__file__": str(ROOT / path)}
    exec(compile(source, path, "exec"), namespace)
    return namespace[symbol]


async def vm_sample(owner, root):
    """Count idle publication attempts and retain the actual relayed step output."""
    job = uuid4()
    output = root / "output"
    trial = output / "task__abc"
    (trial / "agent").mkdir(parents=True)
    task = root / "task"
    task.mkdir()
    (task / "instruction.md").write_text("Fix the failing parser test.\n")
    (trial / "config.json").write_text(
        json.dumps(
            {
                "task": {"path": str(task)},
                "trial_name": trial.name,
                "agent": {"name": "claude-code", "model_name": "claude-haiku-4-5"},
            }
        )
    )
    fixture = ROOT / "packages/ge-core/tests/fixtures/claude-code-2.1.190-stream.jsonl"
    (trial / "agent/claude-code.txt").write_text(fixture.read_text())
    # Create the publisher directory before measuring idle source notifications.
    (trial / ".ge-live").mkdir()
    store = LocalNamedObjectStore(root / "bucket")
    publication = owner(
        store,
        job_id=job,
        phase="agent",
        output_dir=output,
        harbor_log=root / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=1,
    )
    calls, started = 0, asyncio.Event()
    actual = publication.tick

    async def tick():
        """Count actual relay publication attempts before retaining their output."""
        nonlocal calls
        calls += 1
        result = await actual()
        started.set()
        return result

    publication.tick = tick
    stop = asyncio.Event()
    runner = asyncio.create_task(publication.run(stop))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.sleep(0.1)
    before = calls
    await asyncio.sleep(2.15)
    idle = calls - before
    stop.set()
    await asyncio.wait_for(runner, 5)
    await publication.finish()
    steps, _ = await LiveRelayReader(store, job_id=job, phase="agent").steps(
        trial.name, after_sequence=0, after_step=0
    )
    return idle, steps


async def main():
    """Run serial repetitions with fresh directories and warm Python imports."""
    os.umask(0o077)

    class FrozenDatetime(datetime):
        """Keep generated transcript timestamps identical between equivalent samples."""

        @classmethod
        def now(cls, tz=None):
            """Return the fixed transcript time without changing event wait clocks."""
            return cls(2026, 11, 5, 12, 0, tzinfo=UTC)

    live_publisher.datetime = native_tail.datetime = FrozenDatetime
    baseline_vm = original(
        "packages/ge-core/src/ge_core/live/vm.py", "VmLivePublication"
    )

    print(
        json.dumps(
            {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "base": BASE,
                "cache": (
                    "fresh temporary output per sample; warm imports; "
                    "no cold OS-cache claim"
                ),
                "window_vm_seconds": 2.15,
                "vm_startup_warmup_seconds": 0.1,
                "fallback_transcript_clock": "2026-11-05T12:00:00Z",
            }
        )
    )
    cache = Path.home() / ".cache" / "general-environments"
    cache.mkdir(parents=True, exist_ok=True)
    for repeat in range(3):
        with tempfile.TemporaryDirectory(
            prefix="native-files-", dir=cache
        ) as directory:
            root = Path(directory)
            before, old_steps = await vm_sample(baseline_vm, root / "before-vm")
            after, new_steps = await vm_sample(VmLivePublication, root / "after-vm")
            # Job IDs are transport metadata, outside the transcript payload.
            assert old_steps == new_steps, "Relayed transcript changed"
            print(
                json.dumps(
                    {
                        "repeat": repeat + 1,
                        "vm_idle_scans": [before, after],
                        "relayed_steps": len(new_steps),
                        "output_parity": True,
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
