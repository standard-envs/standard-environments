"""Values the secret-scan test modules share."""

import io
import tarfile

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
