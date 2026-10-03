"""Generate separate publication or evaluator-admission Ed25519 key pairs."""

import argparse
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ge_core.runner_publications import publication_authority


def _write_key(path: Path, data: bytes, mode: int) -> None:
    """Remove only this invocation's file if writing or closing it fails."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def generate(directory: Path, purpose: str = "publication") -> tuple[Path, Path, str]:
    """Create a new pair without replacing an existing deployment authority."""
    if purpose not in {"publication", "admission"}:
        raise ValueError("unknown runner key purpose")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    private_path = directory / f"runner-{purpose}-private.pem"
    public_path = directory / f"runner-{purpose}-public.pem"
    if private_path.exists() or public_path.exists():
        raise FileExistsError("runner publication key files already exist")
    key = Ed25519PrivateKey.generate()
    private_bytes = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_bytes = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    _write_key(private_path, private_bytes, 0o600)
    try:
        _write_key(public_path, public_bytes, 0o644)
    except OSError:
        private_path.unlink()
        raise
    return private_path, public_path, publication_authority(key.public_key())


def main() -> None:
    """Print paths and the public fingerprint, never private key material."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument(
        "--purpose", choices=["publication", "admission"], default="publication"
    )
    args = parser.parse_args()
    private_path, public_path, authority = generate(
        args.directory.expanduser().resolve(), args.purpose
    )
    prefix = "admission_" if args.purpose == "admission" else ""
    print(f"{prefix}signing_key_file={private_path}")
    print(f"{prefix}public_key_file={public_path}")
    print(f"authority={authority}")


if __name__ == "__main__":
    main()
