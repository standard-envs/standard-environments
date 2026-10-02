"""Generate a builder-only Ed25519 key and distributable runtime verification key."""

import argparse
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ge_core.runner_publications import publication_authority


def generate(directory: Path) -> tuple[Path, Path, str]:
    """Create a new pair without replacing an existing deployment authority."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    private_path = directory / "runner-publication-private.pem"
    public_path = directory / "runner-publication-public.pem"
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
    with os.fdopen(
        os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as file:
        file.write(private_bytes)
    try:
        with os.fdopen(
            os.open(public_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644), "wb"
        ) as file:
            file.write(public_bytes)
    except OSError:
        private_path.unlink()
        raise
    return private_path, public_path, publication_authority(key.public_key())


def main() -> None:
    """Print paths and the public fingerprint, never private key material."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    private_path, public_path, authority = generate(
        args.directory.expanduser().resolve()
    )
    print(f"signing_key_file={private_path}")
    print(f"public_key_file={public_path}")
    print(f"authority={authority}")


if __name__ == "__main__":
    main()
