"""gRPC's C-core log threshold, set before a service can import grpc."""

from __future__ import annotations

import os


def quiet_grpc_info_logs() -> None:
    """Default `GRPC_VERBOSITY` to ERROR: drops info chatter such as fork_posix's
    "skipping fork() handlers" and keeps real errors; an exported value wins."""
    os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
