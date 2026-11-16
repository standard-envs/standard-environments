"""What the alert-triage tests share: the plugin's paths, the recorded data, and a served world's TLS and names."""

import importlib
import socket
import ssl
import sys
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

HERE = Path(__file__).parent
PLUGIN = HERE.parent
GRAPH = PLUGIN / "src" / "graph"
DATA = HERE / "data"
REPO_ROOT = PLUGIN.parents[2]


WORLD = PLUGIN / "evals" / "generator" / "world"


def world_module(name: str) -> ModuleType:
    """One of the eval's fakes, imported as its sidecar does, from the one world folder."""
    if str(WORLD) not in sys.path:
        sys.path.insert(0, str(WORLD))
    module = importlib.import_module(name)
    assert Path(module.__file__ or "").parent == WORLD, f"{name} came from {module.__file__}, not the eval's world"
    return module


def plugin_root() -> Path:
    """The folder of plugins the repo ships."""
    return PLUGIN.parent


def _named(name: str) -> x509.Name:
    """A certificate name holding one common name."""
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def _usage(*, signs_certificates: bool) -> x509.KeyUsage:
    """What a key is for: an authority's signs certificates, a leaf's signs the TLS greeting."""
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
    """An authority made for this test and a leaf it signed for `hosts`: the authority's file, the server's context."""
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
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(authority_key.public_key()), critical=False)
        .sign(authority_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (folder / "authority.pem").write_bytes(authority.public_bytes(pem))
    (folder / "leaf.pem").write_bytes(leaf.public_bytes(pem))
    key = leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (folder / "leaf.key").write_bytes(key)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "leaf.pem", folder / "leaf.key")
    return folder / "authority.pem", context


def send_to_loopback(monkeypatch: pytest.MonkeyPatch, names: Iterable[str], port: int) -> None:
    """Make this process look `names` up, on any port, as the server on loopback `port`; other names as usual."""
    faked, real = frozenset(names), socket.getaddrinfo
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)  # a proxy would look the faked names up itself

    def resolve(host, wanted, *rest, **named):
        """A faked name is the server; any other name is looked up as it would be."""
        return real("127.0.0.1", port, *rest, **named) if host in faked else real(host, wanted, *rest, **named)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
