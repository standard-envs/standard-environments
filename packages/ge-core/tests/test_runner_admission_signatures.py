"""Admission authority is separate from publication trust and workflow identity."""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ge_core import runner_build_admission as module
from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import (
    publication_authority,
    sign_publication,
    verify_publication,
)


@pytest.mark.parametrize("mode", [0o600, 0o644, None])
def test_worker_issuer_requires_own_private_key_and_signs_current_facts(
    tmp_path, monkeypatch, mode
):
    """Only a mode-0600 evaluator key can authorize the exact current request."""
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "evaluator-admission.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(mode or 0o600)
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(
            runner_publication=SimpleNamespace(
                admission_signing_key_file=path if mode is not None else None
            )
        ),
    )
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40, "c" * 64
    )
    if mode != 0o600:
        with pytest.raises(ValueError, match="admission private key"):
            module.issue_build_admission(request)
        return
    signed = module.issue_build_admission(request)
    monkeypatch.setattr(module, "admission_public_key", lambda: key.public_key())
    module.verify_build_admission(signed)
    assert (
        3540 <= signed.admission_expires_at - int(datetime.now(UTC).timestamp()) <= 3600
    )
    assert signed.workflow_id == request.workflow_id
    assert signed.publication_workflow_id == request.publication_workflow_id
    assert (
        signed.contract == request.contract
        and signed.source_commit == request.source_commit
    )
    monkeypatch.setattr(
        module,
        "admission_public_key",
        lambda: Ed25519PrivateKey.generate().public_key(),
    )
    with pytest.raises(ValueError, match="signature"):
        module.verify_build_admission(signed)


def test_auth_fields_preserve_historical_v2_receipt_payload(monkeypatch):
    """Authorization expiry cannot invalidate a durable publication receipt."""
    publisher, evaluator = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(publisher.public_key()),
    )
    signed = module.authorize_request(request, evaluator, expires_at=1)
    old = sign_publication(
        request, request.repository + "@sha256:" + "d" * 64, publisher
    )
    new = sign_publication(signed, old.digest, publisher)
    import base64
    import json

    legacy_payload = {
        "request": {
            "provider": request.provider,
            "repository": request.repository,
            "contract": request.contract,
            "source_commit": request.source_commit,
            "authority": request.authority,
        },
        "digest": old.digest,
        "version": 2,
    }
    legacy_signature = base64.b64encode(
        publisher.sign(
            json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode()
        )
    ).decode("ascii")
    assert old.signature == new.signature == legacy_signature
    assert verify_publication(new, publisher.public_key())
    assert verify_publication(
        replace(
            new, request=replace(signed, admission_signature="expired transport proof")
        ),
        publisher.public_key(),
    )


def test_key_helper_generates_distinct_admission_pair_without_overwriting(
    tmp_path, monkeypatch
):
    """Separate key purposes never share a private file or publication authority."""
    import importlib.util

    path = (
        Path(__file__).resolve().parents[3] / "infra/beast/runner_publication_keys.py"
    )
    spec = importlib.util.spec_from_file_location("admission_keys", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    publication = helper.generate(tmp_path / "publication")
    admission = helper.generate(tmp_path / "evaluator", "admission")
    assert publication[2] != admission[2]
    assert admission[0].name == "runner-admission-private.pem"
    assert admission[1].name == "runner-admission-public.pem"
    assert admission[0].stat().st_mode & 0o777 == 0o600
    config = SimpleNamespace(
        admission_signing_key_file=admission[0], admission_public_key_file=admission[1]
    )
    monkeypatch.setattr(
        module, "get_settings", lambda: SimpleNamespace(runner_publication=config)
    )
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40, publication[2]
    )
    module.verify_build_admission(module.issue_build_admission(request))
    with pytest.raises(FileExistsError):
        helper.generate(tmp_path / "evaluator", "admission")
