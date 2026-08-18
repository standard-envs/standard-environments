"""Security properties of durable Harbor process identity records."""

from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from ge_core.harbor_runtime import (
    RuntimeRecord,
    _write_record,
    process_start_identity,
    runtime_state,
    signal_runtime,
)
from ge_core.ports.runner import RuntimeState


def test_mismatched_start_identity_is_unknown_and_never_signalled(
    tmp_path: Path,
) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    runtime_path = tmp_path / "runtime.json"
    try:
        identity = process_start_identity(process.pid)
        assert identity is not None
        _write_record(
            runtime_path,
            RuntimeRecord(
                run_id=str(uuid4()),
                pid=process.pid,
                pgid=process.pid,
                start_identity=f"{identity}-reused",
            ),
        )

        assert stat.S_IMODE(runtime_path.stat().st_mode) == 0o600
        assert runtime_state(runtime_path) is RuntimeState.UNKNOWN
        assert signal_runtime(runtime_path, signal.SIGTERM) is False
        assert process.poll() is None
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
