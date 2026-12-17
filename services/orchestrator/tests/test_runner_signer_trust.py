"""Production boot consumes real Secret Manager payloads without partial rotation."""

import base64
import importlib.util
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

script = Path(__file__).resolve().parents[3] / "infra/runner-builder/fetch_trust.py"
spec = importlib.util.spec_from_file_location("signer_trust", script)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def secret_session(*, failed=False, invalid=False, foreign=None):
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
    if foreign == "publication":
        private = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    if foreign == "admission":
        public = (
            ec.generate_private_key(ec.SECP256R1())
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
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
    module.install_trust(
        session,
        "project-test",
        tmp_path / "trust",
        publication_version="1",
        admission_version="1",
    )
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
    assert [url for url, _ in calls] == [
        "https://secretmanager.googleapis.com/v1/projects/project-test/secrets/"
        f"{secret}/versions/1:access"
        for secret in ("ge-runner-publication-private", "ge-runner-admission-public")
    ]


def test_successful_key_rotation_removes_the_replaced_private_key(tmp_path):
    """Repeated starts retain only the complete active generation."""
    directory = tmp_path / "trust"
    session, _, _, _ = secret_session()
    module.install_trust(
        session,
        "project-test",
        directory,
        publication_version="1",
        admission_version="1",
    )
    previous = (directory / "current").resolve()
    session, _, _, _ = secret_session()
    module.install_trust(
        session,
        "project-test",
        directory,
        publication_version="1",
        admission_version="1",
    )
    assert (directory / "current").resolve() != previous
    assert not previous.exists()
    assert len(list(directory.glob("keys-*"))) == 1


@pytest.mark.parametrize("failure", ["denied", "invalid"])
def test_failed_boot_fetch_preserves_the_previous_pair(tmp_path, failure):
    """An inaccessible or malformed second half cannot advance the active pair."""
    directory = tmp_path / "trust"
    session, _, _, _ = secret_session()
    module.install_trust(
        session,
        "project-test",
        directory,
        publication_version="1",
        admission_version="1",
    )
    previous = (directory / "current").readlink()
    session, _, _, _ = secret_session(
        failed=failure == "denied", invalid=failure == "invalid"
    )
    with pytest.raises((RuntimeError, ValueError)):
        module.install_trust(
            session,
            "project-test",
            directory,
            publication_version="1",
            admission_version="1",
        )
    assert (directory / "current").readlink() == previous
    assert len(list(directory.glob("keys-*"))) == 1


@pytest.mark.parametrize("half", ["publication", "admission"])
def test_non_ed25519_key_preserves_the_previous_pair(tmp_path, half):
    """A valid PEM of another key type cannot advance the active pair."""
    directory = tmp_path / "trust"
    session, _, _, _ = secret_session()
    module.install_trust(
        session,
        "project-test",
        directory,
        publication_version="1",
        admission_version="1",
    )
    previous = (directory / "current").readlink()
    session, _, _, _ = secret_session(foreign=half)
    with pytest.raises(ValueError, match="must use Ed25519"):
        module.install_trust(
            session,
            "project-test",
            directory,
            publication_version="1",
            admission_version="1",
        )
    assert (directory / "current").readlink() == previous
    assert len(list(directory.glob("keys-*"))) == 1


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_pointer_commit_preserves_complete_trust(
    tmp_path, monkeypatch, committed
):
    """Interrupted pointer replacement preserves active trust and cleans candidates."""
    directory = tmp_path / "trust"
    session, previous_publication, previous_admission, _ = secret_session()
    module.install_trust(
        session,
        "project-test",
        directory,
        publication_version="1",
        admission_version="1",
    )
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
        module.install_trust(
            session,
            "project-test",
            directory,
            publication_version="1",
            admission_version="1",
        )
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


@pytest.mark.parametrize("half", ["publication", "admission"])
@pytest.mark.parametrize("version", [None, "", "latest", "0", "-1", "1/2", "１２"])
def test_unpinned_secret_versions_preserve_prior_trust_without_fetching(
    tmp_path, half, version
):
    """Validate both version pins before HTTP or changing the active generation."""
    directory = tmp_path / "trust"
    session, _, _, _ = secret_session()
    module.install_trust(
        session,
        "project-test",
        directory,
        publication_version="1",
        admission_version="1",
    )
    previous = (directory / "current").resolve()
    session, _, _, calls = secret_session()
    with pytest.raises(ValueError, match="explicit positive numeric secret versions"):
        module.install_trust(
            session,
            "project-test",
            directory,
            publication_version=version if half == "publication" else "1",
            admission_version=version if half == "admission" else "1",
        )
    assert calls == []
    assert (directory / "current").resolve() == previous
    assert previous.is_dir()
    assert list(directory.glob("keys-*")) == [previous]
    assert not (directory / "current.new").is_symlink()


def test_signer_secret_versions_can_differ(tmp_path):
    """Independent immutable IDs select the operator-coordinated key pair."""
    session, _, _, calls = secret_session()
    module.install_trust(
        session,
        "project-test",
        tmp_path / "trust",
        publication_version="2",
        admission_version="7",
    )
    assert [url for url, _ in calls] == [
        "https://secretmanager.googleapis.com/v1/projects/project-test/secrets/"
        f"{secret}/versions/{version}:access"
        for secret, version in (
            ("ge-runner-publication-private", "2"),
            ("ge-runner-admission-public", "7"),
        )
    ]


def test_boot_passes_explicit_environment_secret_versions(monkeypatch):
    """Systemd's environment pins reach the loader without reading key data."""
    session = object()
    config = SimpleNamespace(project="project-test")
    monkeypatch.setenv("GE_RUNNER_PUBLICATION_PRIVATE_SECRET_VERSION", "2")
    monkeypatch.setenv("GE_RUNNER_ADMISSION_PUBLIC_SECRET_VERSION", "7")
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(runner_publication=SimpleNamespace(cloud_build=config)),
    )
    monkeypatch.setattr(module, "controller_credentials", lambda _: object())
    monkeypatch.setattr(module, "AuthorizedSession", lambda _: nullcontext(session))
    calls = []

    def install(actual_session, project, directory, **versions):
        """Record boot arguments without touching the host's production trust path."""
        calls.append((actual_session, project, directory, versions))

    monkeypatch.setattr(module, "install_trust", install)
    module.main()
    assert calls == [
        (
            session,
            "project-test",
            Path("/var/lib/ge-runner-builder/trust"),
            {"publication_version": "2", "admission_version": "7"},
        )
    ]
