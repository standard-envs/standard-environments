"""Load signer trust from existing Secret Manager secrets before systemd starts."""

from __future__ import annotations

import base64
import os
import shutil
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from google.auth.transport.requests import AuthorizedSession

from ge_core.config import get_settings
from ge_orchestrator.runner_cloud_build import controller_credentials


def install_trust(session: AuthorizedSession, project: str, directory: Path) -> None:
    """Publish both validated halves together; a failed fetch preserves prior trust."""
    values = {}
    for filename, secret in (
        ("runner-publication-private.pem", "ge-runner-publication-private"),
        ("runner-admission-public.pem", "ge-runner-admission-public"),
    ):
        response = session.get(
            f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/"
            f"{secret}/versions/latest:access",
            timeout=20,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise RuntimeError(f"cannot fetch signer trust: {secret}")
        values[filename] = base64.b64decode(
            response.json()["payload"]["data"], validate=True
        )
    private = serialization.load_pem_private_key(
        values["runner-publication-private.pem"], password=None
    )
    admission = serialization.load_pem_public_key(values["runner-admission-public.pem"])
    if not isinstance(private, Ed25519PrivateKey) or not isinstance(
        admission, Ed25519PublicKey
    ):
        raise ValueError("signer trust must use Ed25519")
    values["runner-publication-public.pem"] = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    generation = Path(tempfile.mkdtemp(prefix="keys-", dir=directory))
    pending = directory / "current.new"
    try:
        for filename, value in values.items():
            target = generation / filename
            with target.open("xb") as output:
                os.chmod(target, 0o600)
                output.write(value)
        pending.unlink(missing_ok=True)
        pending.symlink_to(generation.name, target_is_directory=True)
        pending.replace(directory / "current")
    except BaseException:
        if (directory / "current").resolve() != generation.resolve():
            if pending.resolve() == generation.resolve():
                pending.unlink(missing_ok=True)
            for target in generation.iterdir():
                target.unlink()
            generation.rmdir()
        raise
    for previous in directory.glob("keys-*"):
        if previous != generation and previous.is_dir() and not previous.is_symlink():
            shutil.rmtree(previous)


def main() -> None:
    """Use refreshable VM credentials; never copy a laptop ADC file to production."""
    config = get_settings().runner_publication.cloud_build
    if config is None:
        raise RuntimeError("signer Cloud Build settings are required")
    with AuthorizedSession(controller_credentials(config)) as session:
        install_trust(session, config.project, Path("/var/lib/ge-runner-builder/trust"))


if __name__ == "__main__":
    main()
