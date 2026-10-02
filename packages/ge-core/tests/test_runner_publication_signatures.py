"""The configured build authority authenticates immutable runner publications."""

from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ge_core import runner_publications as module
from ge_core.runner_images import RunnerImageRequest, build_request, publication_from


@pytest.fixture
def authority(tmp_path, monkeypatch):
    """Write realistic PEM fixtures without exposing any private value."""
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "private.pem"
    public = tmp_path / "public.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private.chmod(0o600)
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    config = SimpleNamespace(public_key_file=public, signing_key_file=private)
    monkeypatch.setattr(
        module, "get_settings", lambda: SimpleNamespace(runner_publication=config)
    )
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        module.publication_authority(key.public_key()),
    )
    return key, request, config


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "provider",
        "repository",
        "contract",
        "source_commit",
        "digest",
        "authority",
        "signature",
        "unsigned",
        "version",
    ],
)
def test_signed_receipt_binds_every_build_fact(authority, change):
    """A copied signature cannot authenticate altered provenance or another digest."""
    key, request, _ = authority
    receipt = module.sign_publication(
        request, request.repository + "@sha256:" + "c" * 64, key
    )
    value = asdict(receipt)
    if change in {"provider", "repository", "contract", "source_commit", "authority"}:
        value["request"][change] = {
            "provider": "awsbatch",
            "repository": "other.test/ge/runner",
            "contract": "d" * 16,
            "source_commit": "e" * 40,
            "authority": "f" * 64,
        }[change]
        if change == "repository":
            value["digest"] = value["request"]["repository"] + "@sha256:" + "c" * 64
    elif change == "digest":
        value["digest"] = request.repository + "@sha256:" + "d" * 64
    elif change == "version":
        value["version"] = 1
    elif change == "signature":
        value["signature"] = "not base64!"
    elif change == "unsigned":
        value["signature"] = ""
    parsed = publication_from(value)
    assert (
        parsed is not None and module.verify_publication(parsed, module.public_key())
    ) is (change == "none")


def test_key_rotation_changes_workflow_scope_without_changing_contract(authority):
    """A new authority cannot reuse old completed results or alter toolchain tags."""
    key, request, _ = authority
    another = Ed25519PrivateKey.generate()
    rotated = replace(
        request, authority=module.publication_authority(another.public_key())
    )
    receipt = module.sign_publication(
        request, request.repository + "@sha256:" + "c" * 64, key
    )
    assert not module.verify_publication(receipt, another.public_key())
    assert rotated.workflow_id != request.workflow_id
    assert rotated.publication_workflow_id != request.publication_workflow_id
    assert rotated.tag == request.tag
    assert "/v2/" in request.workflow_id
    assert module.verify_publication(receipt, module.signing_key(request).public_key())


@pytest.mark.parametrize(
    "failure",
    [
        "missing_public",
        "missing_private",
        "bad_public",
        "bad_private",
        "wrong_key",
        "mode",
        "request_authority",
    ],
)
def test_key_configuration_refuses_before_a_build(authority, failure):
    """Unset, malformed or unsafe keys are permanent configuration failures."""
    _, request, config = authority
    if failure == "missing_public":
        config.public_key_file = None
    elif failure == "missing_private":
        config.signing_key_file = None
    elif failure == "bad_public":
        config.public_key_file.write_text("not a PEM")
    elif failure == "bad_private":
        config.signing_key_file.write_text("not a PEM")
    elif failure == "wrong_key":
        config.signing_key_file.write_bytes(
            Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    elif failure == "mode":
        config.signing_key_file.chmod(0o644)
    else:
        request = replace(request, authority="f" * 64)
    with pytest.raises(
        module.RunnerPublicationConfigurationError, match="configuration"
    ):
        module.signing_key(request)


def test_worker_build_request_needs_external_verification_trust(authority, monkeypatch):
    """A repairable image cannot start preparation without configured public trust."""
    _, _, config = authority
    config.public_key_file = None
    monkeypatch.setattr(
        "ge_core.runner_images.hosted_metadata", lambda: {"source_commit": "b" * 40}
    )
    monkeypatch.setattr(
        "ge_core.runner_images.worker_runner_contract_digest", lambda: "a" * 16
    )
    with pytest.raises(
        module.RunnerPublicationConfigurationError, match="PUBLIC_KEY_FILE"
    ):
        build_request("gcpbatch", "registry.test/ge/runner:old")


def test_signer_startup_preflight_needs_no_build_request(authority):
    """Worker startup validates its real key identity before any request is admitted."""
    key, _, config = authority
    assert module.publication_authority(
        module.signing_key().public_key()
    ) == module.publication_authority(key.public_key())
    config.signing_key_file = None
    with pytest.raises(
        module.RunnerPublicationConfigurationError, match="SIGNING_KEY_FILE"
    ):
        module.signing_key()


def test_key_generation_keeps_private_material_out_of_output(
    tmp_path, capsys, monkeypatch
):
    """The repeatable helper creates private mode 0600 and refuses replacement."""
    import importlib.util
    import sys
    from pathlib import Path

    script = (
        Path(__file__).resolve().parents[3] / "infra/beast/runner_publication_keys.py"
    )
    spec = importlib.util.spec_from_file_location("runner_keys", script)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    monkeypatch.setattr(sys, "argv", [str(script), "--directory", str(tmp_path)])
    helper.main()
    output = capsys.readouterr().out
    private = tmp_path / "runner-publication-private.pem"
    public = tmp_path / "runner-publication-public.pem"
    assert private.stat().st_mode & 0o777 == 0o600
    assert public.exists()
    assert "PRIVATE KEY" not in output and "PUBLIC KEY" not in output
    assert set(line.split("=", 1)[0] for line in output.splitlines()) == {
        "signing_key_file",
        "public_key_file",
        "authority",
    }
    original = private.read_bytes()
    with pytest.raises(FileExistsError):
        helper.main()
    assert private.read_bytes() == original
