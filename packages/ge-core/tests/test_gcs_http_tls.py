"""A Google session parses the certificate list once, as strict as stock requests."""

import datetime
import ssl
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from google.auth.credentials import AnonymousCredentials
from requests.adapters import HTTPAdapter

from ge_core.gcs_http import gcs_client
from ge_core.google_http import GoogleHTTPAdapter


class _Site(NamedTuple):
    """A local HTTPS server for `localhost`, its authority and a client certificate."""

    url: str
    authority: str
    other_authority: str
    client_pem: str


class _Reply(BaseHTTPRequestHandler):
    """Answer and close, so every request opens a new connection."""

    def do_GET(self) -> None:
        """Send two bytes."""
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        """Stay quiet."""


class _Server(ThreadingHTTPServer):
    """A server that says nothing when a client refuses its certificate. The default
    queue of 5 drops some of eight connections made at once, which retry after 1 s."""

    request_queue_size = 32

    def handle_error(self, request: object, client_address: object) -> None:
        """Drop the refused handshake."""


def _authority(path: Path) -> tuple[ec.EllipticCurvePrivateKey, x509.Name]:
    """Write a made-up certificate authority to *path*; return its key and name."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, path.stem)])
    usage = {
        field: field in ("key_cert_sign", "crl_sign")
        for field in (
            "digital_signature",
            "content_commitment",
            "key_encipherment",
            "data_encipherment",
            "key_agreement",
            "key_cert_sign",
            "crl_sign",
            "encipher_only",
            "decipher_only",
        )
    }
    certificate = (
        _certificate(name, name, key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(**usage), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return key, name


def _certificate(
    subject: x509.Name, issuer: x509.Name, public_key: ec.EllipticCurvePublicKey
) -> x509.CertificateBuilder:
    """The fields every certificate here shares."""
    now = datetime.datetime.now(datetime.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False
        )
    )


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Site]:
    """Serve `localhost` under one authority; the other signs nothing."""
    folder = tmp_path_factory.mktemp("tls")
    signer, issuer = _authority(folder / "signer.pem")
    _authority(folder / "stranger.pem")
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        _certificate(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]),
            issuer,
            key.public_key(),
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()),
            critical=False,
        )
        .sign(signer, hashes.SHA256())
    )
    pem = folder / "server.pem"
    pem.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pem)
    server = _Server(("127.0.0.1", 0), _Reply)
    server.socket = context.wrap_socket(
        server.socket, server_side=True, do_handshake_on_connect=False
    )
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield _Site(
        f"https://localhost:{server.server_port}/",
        str(folder / "signer.pem"),
        str(folder / "stranger.pem"),
        str(pem),
    )
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.fixture(autouse=True)
def _no_proxy_or_bundle_from_the_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep this machine's proxy and certificate settings out of the requests."""
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The file of every certificate list a TLS context parses."""
    seen: list[str | None] = []
    parse = ssl.SSLContext.load_verify_locations

    def counted(
        self: ssl.SSLContext,
        cafile: str | None = None,
        capath: str | None = None,
        cadata: str | bytes | None = None,
    ) -> None:
        """Note the file, then parse it."""
        seen.append(cafile)
        parse(self, cafile, capath, cadata)

    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", counted)
    return seen


def _trust(monkeypatch: pytest.MonkeyPatch, bundle: str) -> None:
    """Make *bundle* the list requests trusts by default."""
    monkeypatch.setattr("requests.adapters.DEFAULT_CA_BUNDLE_PATH", bundle)


def _session(adapter: HTTPAdapter | None = None) -> requests.Session:
    """A session whose HTTPS requests use *adapter*, ours unless given."""
    session = requests.Session()
    session.mount("https://", adapter or GoogleHTTPAdapter())
    return session


def test_a_gcs_client_parses_the_list_once_for_many_connections(
    site, loads, monkeypatch
):
    """Eight new connections, opened together by a new client, share one parse."""
    _trust(monkeypatch, site.authority)
    client = gcs_client(project="p", credentials=AnonymousCredentials())
    try:
        with ThreadPoolExecutor(8) as pool:
            replies = list(pool.map(client._http.get, [site.url] * 8))
    finally:
        client.close()

    assert [reply.status_code for reply in replies] == [200] * 8
    assert loads == [site.authority]


def test_an_unknown_authority_is_refused(site, monkeypatch):
    """A server signed by an authority off the list gets no request, even when the
    system's own list has it."""
    _trust(monkeypatch, site.other_authority)
    monkeypatch.setenv("SSL_CERT_FILE", site.authority)
    with (
        _session() as session,
        pytest.raises(requests.exceptions.SSLError, match="CERTIFICATE_VERIFY_FAILED"),
    ):
        session.get(site.url)


def test_a_wrong_host_name_is_refused(site, monkeypatch):
    """A trusted certificate for another name gets no request."""
    _trust(monkeypatch, site.authority)
    with (
        _session() as session,
        pytest.raises(requests.exceptions.SSLError, match="certificate is not valid"),
    ):
        session.get(site.url.replace("localhost", "127.0.0.1"))


def test_the_handshake_settings_match_the_stock_adapter(site, monkeypatch):
    """Both adapters hand the socket the same checks, versions, ciphers and list."""
    _trust(monkeypatch, site.authority)
    settings = []
    wrap = ssl.SSLContext.wrap_socket

    def noted(self: ssl.SSLContext, *args, **kwargs):
        """Note the client context's settings at the handshake."""
        if not kwargs.get("server_side") and self.protocol == ssl.PROTOCOL_TLS_CLIENT:
            settings.append(
                (
                    self.verify_mode,
                    self.check_hostname,
                    self.hostname_checks_common_name,
                    self.verify_flags,
                    self.minimum_version,
                    self.maximum_version,
                    self.options,
                    [cipher["name"] for cipher in self.get_ciphers()],
                    self.get_ca_certs(binary_form=True),
                )
            )
        return wrap(self, *args, **kwargs)

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", noted)
    for adapter in (HTTPAdapter(), GoogleHTTPAdapter()):
        with _session(adapter) as session:
            assert session.get(site.url).status_code == 200

    stock, ours = settings
    assert ours == stock
    assert ours[:2] == (ssl.CERT_REQUIRED, True)


@pytest.mark.parametrize(
    ("ours", "system", "outcome"),
    [
        ("authority", "other_authority", "Tunnel connection failed: 501"),
        ("other_authority", "authority", "CERTIFICATE_VERIFY_FAILED"),
    ],
)
def test_an_https_proxy_is_checked_against_the_same_list(
    site, monkeypatch, ours, system, outcome
):
    """A proxy on requests' list is asked to CONNECT, which this server answers 501; one
    only on the system's list is refused before that."""
    _trust(monkeypatch, getattr(site, ours))
    monkeypatch.setenv("SSL_CERT_FILE", getattr(site, system))
    with _session() as session:
        session.proxies = {"https": site.url}
        with pytest.raises(requests.exceptions.RequestException, match=outcome):
            session.get("https://storage.invalid/")


@pytest.mark.parametrize("source", ["environment", "session", "request"])
def test_a_chosen_bundle_replaces_the_default_list(site, monkeypatch, source):
    """A named bundle is the only list trusted, before and after a default request."""
    _trust(monkeypatch, site.authority)
    with _session() as session:
        assert session.get(site.url).status_code == 200
        request = {}
        if source == "environment":
            monkeypatch.setenv("REQUESTS_CA_BUNDLE", site.other_authority)
        elif source == "session":
            session.verify = site.other_authority
        else:
            request = {"verify": site.other_authority}
        with pytest.raises(requests.exceptions.SSLError):
            session.get(site.url, **request)

        monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
        session.verify = True
        assert session.get(site.url).status_code == 200


def test_verify_false_stays_with_its_own_request(site, monkeypatch):
    """Turning checks off for one request leaves the next one checked."""
    _trust(monkeypatch, site.other_authority)
    with _session() as session:
        with pytest.warns(match="Unverified HTTPS request"):
            assert session.get(site.url, verify=False).status_code == 200
        with pytest.raises(requests.exceptions.SSLError):
            session.get(site.url)


def test_a_client_certificate_never_reaches_the_shared_context(site, monkeypatch):
    """A request with its own certificate loads it into its own context only."""
    _trust(monkeypatch, site.authority)
    holders, used = [], []
    load, wrap = ssl.SSLContext.load_cert_chain, ssl.SSLContext.wrap_socket

    def loaded(self: ssl.SSLContext, *args, **kwargs) -> None:
        """Note the context a client certificate goes into."""
        holders.append(self)
        load(self, *args, **kwargs)

    def wrapped(self: ssl.SSLContext, *args, **kwargs):
        """Note each client context at its handshake."""
        if not kwargs.get("server_side") and self.protocol == ssl.PROTOCOL_TLS_CLIENT:
            used.append(self)
        return wrap(self, *args, **kwargs)

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", loaded)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrapped)
    with _session() as session:
        assert session.get(site.url).status_code == 200
        assert session.get(site.url, cert=site.client_pem).status_code == 200
        assert session.get(site.url).status_code == 200

    default, with_certificate, default_again = used
    assert holders == [with_certificate]
    assert default is default_again is not with_certificate
