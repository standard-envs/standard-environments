"""The runner image's entrypoint: install the launching worker's own wheels from
the lane's CAS, then exec the phase module. Standalone: stdlib plus the SDKs."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

#: Where the wheels live: `gs://<bucket>` or `s3://<bucket>/<prefix>`.
CODE_STORE_ENV = "GE_CODE_STORE"
#: Space-separated `<wheel filename>=sha256:<hex>` entries.
CODE_WHEELS_ENV = "GE_CODE_WHEELS"
_WHEEL_NAME = re.compile(r"^[A-Za-z0-9_.+-]+\.whl$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class BootstrapError(RuntimeError):
    """The job's code could not be installed; the phase never starts."""


def parse_wheels(value: str) -> list[tuple[str, str]]:
    wheels = []
    for entry in value.split():
        name, _, digest = entry.partition("=")
        if not _WHEEL_NAME.match(name) or not _DIGEST.match(digest):
            raise BootstrapError(f"malformed {CODE_WHEELS_ENV} entry: {entry!r}")
        wheels.append((name, digest))
    if not wheels:
        raise BootstrapError(f"{CODE_WHEELS_ENV} names no wheels")
    return wheels


def cas_key(prefix: str, digest: str) -> str:
    """The CAS layout `GcsStorage` and `S3Storage` both write."""
    hexdigest = digest.removeprefix("sha256:")
    key = f"sha256/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest}"
    return f"{prefix}/{key}" if prefix else key


def _reader(store: str):
    scheme, _, rest = store.partition("://")
    bucket, _, prefix = rest.partition("/")
    if scheme == "gs" and bucket:
        from google.cloud import storage

        blobs = storage.Client().bucket(bucket)
        return lambda digest: blobs.blob(cas_key(prefix, digest)).download_as_bytes()
    if scheme == "s3" and bucket:
        import boto3

        s3 = boto3.client("s3")

        def read(digest: str) -> bytes:
            reply = s3.get_object(Bucket=bucket, Key=cas_key(prefix, digest))
            return reply["Body"].read()

        return read
    raise BootstrapError(f"unsupported {CODE_STORE_ENV}: {store!r}")


def install(store: str, wheels: list[tuple[str, str]], target: Path) -> None:
    read = _reader(store)
    paths = []
    for name, digest in wheels:
        data = read(digest)
        actual = "sha256:" + hashlib.sha256(data).hexdigest()
        if actual != digest:
            raise BootstrapError(f"{name} is {actual} in the store, not {digest}")
        path = target / name
        path.write_bytes(data)
        paths.append(str(path))
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--no-deps",
            "--no-index",
            "--disable-pip-version-check",
            "--root-user-action=ignore",
            *paths,
        ],
        check=True,
    )


def main(argv: list[str]) -> None:
    if not argv:
        raise BootstrapError("usage: runner_bootstrap.py <module> [args...]")
    store = os.environ.get(CODE_STORE_ENV, "")
    wheels = parse_wheels(os.environ.get(CODE_WHEELS_ENV, ""))
    with tempfile.TemporaryDirectory(prefix="ge-code-") as scratch:
        install(store, wheels, Path(scratch))
    os.execv(sys.executable, [sys.executable, "-m", argv[0], *argv[1:]])


if __name__ == "__main__":
    main(sys.argv[1:])
