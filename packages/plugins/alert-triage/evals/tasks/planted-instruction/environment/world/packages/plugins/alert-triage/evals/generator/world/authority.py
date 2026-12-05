"""The world's certificate authority: made where the world runs, with one leaf for every host it fakes."""

from __future__ import annotations

import ssl
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

#: The authority's public certificate, the one file a caller of the world is given to trust.
AUTHORITY = "authority.pem"


def _named(name: str) -> x509.Name:
    """A certificate name holding one common name."""
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def _usage(*, signs_certificates: bool) -> x509.KeyUsage:
    """What a key is for: an authority's signs certificates, a leaf's signs the TLS greeting."""
    # cryptography refuses encipher_only or decipher_only set to True without key_agreement, and accepts False
    # (pinned 50.0.2); test_eval_world_sidecar builds both certificates over real TLS.
    return x509.KeyUsage(
        digital_signature=not signs_certificates,
        key_cert_sign=signs_certificates,
        crl_sign=signs_certificates,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        encipher_only=False,
        decipher_only=False,
    )


def certificate(folder: Path, hosts: Iterable[str]) -> tuple[Path, ssl.SSLContext]:
    """A new authority and a leaf it signed for `hosts`, written to `folder` with the leaf's private key, so `folder`
    stays inside the world; returns the authority's file and the server's context."""
    start = datetime.now(UTC) - timedelta(minutes=5)
    authority_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    builder = x509.CertificateBuilder().not_valid_before(start).not_valid_after(start + timedelta(days=1))
    authority = (
        builder.subject_name(_named("eval world authority"))
        .issuer_name(_named("eval world authority"))
        .public_key(authority_key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(authority_key.public_key()), critical=False)
        .add_extension(_usage(signs_certificates=True), critical=True)
        .sign(authority_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = (
        builder.subject_name(_named("eval world"))
        .issuer_name(authority.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host) for host in hosts]), critical=False)
        .add_extension(_usage(signs_certificates=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(authority_key.public_key()), critical=False)
        .sign(authority_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (folder / AUTHORITY).write_bytes(authority.public_bytes(pem))
    (folder / "leaf.pem").write_bytes(leaf.public_bytes(pem))
    key = folder / "leaf.key"
    # A folder or key an earlier run made keeps its mode through `mkdir` and `touch`, so both are set before the
    # new private key is written.
    # Review (headless, 2026-12-05), not changed: both certificates written above are public. `folder` is the
    # world's own, as the docstring says: the sidecar passes its `tls` folder and publishes a copy of the authority.
    # `chmod` raises on a folder another user owns and the world stops, since that user could replace the key.
    folder.chmod(0o700)
    key.touch(mode=0o600)
    key.chmod(0o600)
    key.write_bytes(leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "leaf.pem", key)
    return folder / AUTHORITY, context
