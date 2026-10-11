"""Values the secret-scan test modules share."""

import io
import tarfile
import time
from collections.abc import Callable

from ge_core import secret_scan
from ge_core.secret_scan import platform_key

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8" * 2
PLATFORM = platform_key(secret_scan.DEFAULT_KEY_PREFIX)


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
    work takes about 4x and quadratic 16x. Best of three, so a stall cannot decide."""

    def best(n: int) -> float:
        """The fastest of three timed runs of *work* at *n*."""
        runs = []
        for _ in range(3):
            started = time.perf_counter()
            work(n)
            runs.append(time.perf_counter() - started)
        return min(runs)

    return best(4 * size) < 8 * best(size)
