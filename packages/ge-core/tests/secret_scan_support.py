"""Values the secret-scan test modules share."""

import io
import tarfile
import time
from collections.abc import Callable

from ge_core import secret_scan
from ge_core.secret_scan import platform_key

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8" * 2
PLATFORM = platform_key(secret_scan.DEFAULT_KEY_PREFIX)
#: Vendor tokens whose characters all fall in base64url, so one can occur by chance
#: inside an opaque blob such as a Codex reasoning record's `encrypted_content`.
BLOB_TOKENS = (
    "hf_" + "fOUq3Zr8Tn" * 3 + "Kq3Z",
    "ghp_" + "c4D5e6F7" * 4 + "a1B2",
    "sk-ant-api03-" + "A1b2C3d4" * 5,
    "sk-proj-" + "B2c3D4e5" * 3,
    "AIza" + "D5e6F7g8" * 4 + "H9i",
    "xoxb-" + "1234abcd" * 3,
    "AKIA" + "IOSFODNN7EXAMPLE",
    "github_pat_" + "a1B2c3D4e5" * 3,
)


def rollout_line(blob: str) -> str:
    """One Codex rollout JSONL record as the CLI writes it: a reasoning item holding
    *blob*."""
    return (
        '{"timestamp":"2026-10-13T18:09:02.114Z","type":"response_item","payload":'
        '{"type":"reasoning","summary":[],"content":null,"encrypted_content":"'
        + blob
        + '"}}'
    )


def blob_around(token: str) -> str:
    """A base64url `encrypted_content` holding *token* after a `-`, as the one flagged
    on 2026-11-04 did."""
    return (
        "gAAAAABpLdN3s2c0gXH65qyMaF43DdN-TjFkq-Bw23qCEW7Y8ReqKhTlMGVebI5YwlVaJ3_-"
        + token
        + "-Lq0_xQe7vRk"
    )


def tar_of(files: dict[str, bytes], mode: str = "w", **kwargs: object) -> bytes:
    """A tar (gzipped under `w:gz`) holding *files* by path."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode, **kwargs) as archive:  # type: ignore[call-overload]
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def grows_linearly(work: Callable[[int], object], size: int) -> bool:
    """Whether *work* at four times *size* takes under 8x its time at *size*: linear
    work takes about 4x and quadratic 16x. Best of three by the process's CPU time."""

    def best(n: int) -> float:
        """The least CPU time of three runs of *work* at *n*."""
        # CPU time, not the wall clock: on 2026-11-15 at a load average of 211 a held-up
        # run failed a linear case in the gate, with wall ratios from 1.3x to 6.6x.
        runs = []
        for _ in range(3):
            started = time.process_time()
            work(n)
            runs.append(time.process_time() - started)
        return min(runs)

    return best(4 * size) < 8 * best(size)
