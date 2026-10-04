"""Production boot consumes real Secret Manager payloads without partial rotation."""

import base64
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

script = Path(__file__).resolve().parents[3] / "infra/runner-builder/fetch_trust.py"
spec = importlib.util.spec_from_file_location("signer_trust", script)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def secret_session(*, failed=False, invalid=False):
    """Serve the same base64 payload envelope Secret Manager returns in production."""
    publication = Ed25519PrivateKey.generate()
    admission = Ed25519PrivateKey.generate().public_key()
    private = publication.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public = admission.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    calls = []

    def get(url, **kwargs):
        """Fail the second half without returning secret material in an exception."""
        calls.append((url, kwargs))
        data = private if "publication-private" in url else public
        status = 403 if failed and "admission-public" in url else 200
        if invalid and "admission-public" in url:
            data = b"invalid public key"
        payload = {"payload": {"data": base64.b64encode(data).decode()}}
        return SimpleNamespace(status_code=status, json=lambda: payload)

    return SimpleNamespace(get=get), publication.public_key(), admission, calls


def test_boot_fetches_and_validates_the_existing_signer_halves(tmp_path):
    """Both signed protocols receive their correct halves with private permissions."""
    session, publication, admission, calls = secret_session()
    module.install_trust(session, "project-test", tmp_path / "trust")
    current = tmp_path / "trust/current"
    assert current.is_symlink()
    for filename, expected in (
        ("runner-publication-public.pem", publication),
        ("runner-admission-public.pem", admission),
    ):
        path = current / filename
        actual = serialization.load_pem_public_key(path.read_bytes())
        assert actual.public_bytes_raw() == expected.public_bytes_raw()
        assert path.stat().st_mode & 0o777 == 0o600
    assert (current / "runner-publication-private.pem").stat().st_mode & 0o777 == 0o600
    assert len(calls) == 2
    assert all(
        kwargs == {"timeout": 20, "allow_redirects": False} for _, kwargs in calls
    )
    assert all("/versions/latest:access" in url for url, _ in calls)


def test_successful_key_rotation_removes_the_replaced_private_key(tmp_path):
    """Repeated starts retain only the complete active generation."""
    directory = tmp_path / "trust"
    session, _, _, _ = secret_session()
    module.install_trust(session, "project-test", directory)
    previous = (directory / "current").resolve()
    session, _, _, _ = secret_session()
    module.install_trust(session, "project-test", directory)
    assert (directory / "current").resolve() != previous
    assert not previous.exists()
    assert len(list(directory.glob("keys-*"))) == 1


@pytest.mark.parametrize("failure", ["denied", "invalid"])
def test_failed_boot_fetch_preserves_the_previous_pair(tmp_path, failure):
    """An inaccessible or malformed second half cannot advance the active pair."""
    directory = tmp_path / "trust"
    session, _, _, _ = secret_session()
    module.install_trust(session, "project-test", directory)
    previous = (directory / "current").readlink()
    session, _, _, _ = secret_session(
        failed=failure == "denied", invalid=failure == "invalid"
    )
    with pytest.raises((RuntimeError, ValueError)):
        module.install_trust(session, "project-test", directory)
    assert (directory / "current").readlink() == previous
    assert len(list(directory.glob("keys-*"))) == 1


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_pointer_commit_preserves_complete_trust(
    tmp_path, monkeypatch, committed
):
    """Interrupted pointer replacement preserves active trust and cleans candidates."""
    directory = tmp_path / "trust"
    session, previous_publication, previous_admission, _ = secret_session()
    module.install_trust(session, "project-test", directory)
    previous = (directory / "current").resolve()
    session, publication, admission, _ = secret_session()
    replace = Path.replace

    def interrupted_replace(path, target):
        """Perform the actual rename before interrupting only the committed case."""
        assert path == directory / "current.new"
        assert target == directory / "current"
        if committed:
            replace(path, target)
        raise KeyboardInterrupt("trust pointer commit interrupted")

    monkeypatch.setattr(Path, "replace", interrupted_replace)
    with pytest.raises(KeyboardInterrupt, match="trust pointer commit interrupted"):
        module.install_trust(session, "project-test", directory)
    current = directory / "current"
    assert current.is_dir()
    if committed:
        assert current.resolve() != previous
        expected_publication, expected_admission = publication, admission
        assert len(list(directory.glob("keys-*"))) == 2
    else:
        assert current.resolve() == previous
        expected_publication, expected_admission = (
            previous_publication,
            previous_admission,
        )
        assert list(directory.glob("keys-*")) == [previous]
    assert previous.is_dir()
    assert not (directory / "current.new").is_symlink()
    private = serialization.load_pem_private_key(
        (current / "runner-publication-private.pem").read_bytes(), password=None
    )
    assert (
        private.public_key().public_bytes_raw()
        == expected_publication.public_bytes_raw()
    )
    for filename, expected in (
        ("runner-publication-public.pem", expected_publication),
        ("runner-admission-public.pem", expected_admission),
    ):
        actual = serialization.load_pem_public_key((current / filename).read_bytes())
        assert actual.public_bytes_raw() == expected.public_bytes_raw()
