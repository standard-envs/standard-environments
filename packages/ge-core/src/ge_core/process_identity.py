"""Which process a pid names right now, without importing the workspace.

A pid can be reused once its process ends, so a marker that keeps only the number is
ambiguous. This reads the kernel's own start identity and needs only the standard
library, so the pre-push hook's bare interpreter can use it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

__all__ = ["process_start_identity"]

#: The interpreter's own Popen, kept so a caller patching `subprocess.Popen` for its
#: children does not intercept this probe.
_SYSTEM_POPEN = subprocess.Popen


def process_start_identity(pid: int) -> str | None:
    """Return a kernel-backed identity that changes when a pid is reused."""
    if pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text()
            # comm is parenthesised and may contain spaces or right parens. The
            # final right paren is the only safe boundary before field 3.
            fields_after_comm = stat_text[stat_text.rfind(")") + 2 :].split()
            start_ticks = fields_after_comm[19]  # proc_pid_stat(5), field 22
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except (OSError, UnicodeError, IndexError, ValueError):
            return None
        if not start_ticks or not boot_id:
            return None
        return f"linux:{boot_id}:{start_ticks}"

    if sys.platform == "darwin":
        ps = Path("/bin/ps")
        if not ps.exists():
            ps = Path("/usr/bin/ps")
        try:
            process = _SYSTEM_POPEN(
                [str(ps), "-o", "lstart=", "-p", str(pid)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            )
            stdout, _ = process.communicate(timeout=5)
        except (OSError, UnicodeError, ValueError):
            return None
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            return None
        started = stdout.strip()
        if process.returncode != 0 or not started or "\n" in started:
            return None
        return f"darwin:{started}"

    return None
