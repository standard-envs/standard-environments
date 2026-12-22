"""Private trace staging and upload sessions with synthetic credentials only."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path

import httpx
import pytest

from ge_cli import _push, _traces
from ge_core.models.credential import PROVIDER_CREDENTIAL_ENV_NAMES

LOGIN = _push.Login("https://se.test/api/ge", "ge-sk-synthetic.login-0123456789")
OPAQUE = "opaque-provider-credential-0192837465"
SHAPED = "sk-ant-api03-" + "aB4x" * 24


@pytest.fixture
def traces(tmp_path, monkeypatch):
    """Supply a lead and lane without reading any real credentials or trace logs."""
    for name in PROVIDER_CREDENTIAL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", OPAQUE)
    monkeypatch.setenv("UNRELATED_VALUE", "ordinary-environment-value")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    paths = {}
    for name in ("lead.jsonl", "lead/subagents/agent-child.jsonl"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"message": f"{LOGIN.key} {OPAQUE} {SHAPED} ordinary-environment-value"}
            )
            + "\n"
        )
        paths[name] = path
    monkeypatch.setattr(_traces, "discover_groups", lambda _: [paths])
    return paths


class Platform:
    """Record an upload session and optionally corrupt one target or fail finalize."""

    def __init__(self, traces, *, corrupt=False, fail=False):
        """Keep the synthetic source mapping and requested failure mode."""
        self.traces, self.corrupt, self.fail = traces, corrupt, fail
        self.listed, self.sent, self.deleted = [], [], False

    def __call__(self, request):
        """Serve signed storage targets with no actual network calls."""
        if request.method == "POST" and request.url.path.endswith("/uploads"):
            body = json.loads(request.read())
            assert body["kind"] == "trace_group" and body["folder"] == "Work"
            self.listed = body["files"]
            return httpx.Response(201, json={"session_id": "s1"})
        if request.url.path.endswith("/targets"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "ordinal": i,
                            "path": "other.jsonl" if self.corrupt else f["path"],
                            "size": f["size"],
                            "protocol": "signed_put",
                            "url": f"https://storage.test/{i}",
                        }
                        for i, f in enumerate(self.listed)
                    ],
                    "next_start": None,
                },
            )
        if request.method == "PUT":
            assert "authorization" not in request.headers
            staged = list((Path.home() / ".cache").rglob("*.jsonl"))
            assert staged and all(
                stat.S_IMODE(p.stat().st_mode) == 0o600 for p in staged
            )
            self.sent.append(request.read())
            return httpx.Response(200)
        if request.method == "DELETE":
            self.deleted = True
            return httpx.Response(204)
        assert request.url.path.endswith("/finalize")
        return httpx.Response(
            500 if self.fail else 201,
            json={"group_id": "g1", "status": "uploaded", "lane_count": 2},
        )


def test_mask_before_digest_and_upload(traces):
    """Both lanes upload masked text with the digest of those exact bytes."""
    platform = Platform(traces)
    with httpx.Client(transport=httpx.MockTransport(platform)) as client:
        groups = _traces.push(LOGIN, client, list(traces.values()), folder=" Work ")
    assert groups[0]["lane_count"] == 2 and len(platform.sent) == 2
    for metadata, body in zip(platform.listed, platform.sent, strict=True):
        assert metadata["digest"] == "sha256:" + hashlib.sha256(body).hexdigest()
        assert metadata["size"] == len(body)
        assert b"[redacted:" in body and b"ordinary-environment-value" in body
        assert all(
            secret.encode() not in body for secret in (LOGIN.key, OPAQUE, SHAPED)
        )
    assert LOGIN.key in next(iter(traces.values())).read_text()
    assert not list((Path.home() / ".cache").rglob("*.jsonl"))


@pytest.mark.parametrize(
    "mode", ["corrupt", "fail", "change", "utf8", "nul", "empty", "filename"]
)
def test_refusal_cleanup(traces, mode, monkeypatch):
    """Invalid inputs send no bytes; failures clean staging and the session."""
    if mode in ("utf8", "nul"):
        next(iter(traces.values())).write_bytes(
            b"\xff" if mode == "utf8" else b"text\x00secret"
        )
    if mode == "filename":
        renamed = {name.replace("lead", OPAQUE): path for name, path in traces.items()}
        traces.clear()
        traces.update(renamed)
    if mode == "change":
        original = _traces.Scrubber.__call__

        def mutate(scrubber, text):
            """Grow the file on each call so its size differs on any clock tick."""
            with next(iter(traces.values())).open("a") as handle:
                handle.write("x")
            return original(scrubber, text)

        monkeypatch.setattr(_traces.Scrubber, "__call__", mutate)
    platform = Platform(traces, **{mode: True} if mode in ("corrupt", "fail") else {})
    with (
        httpx.Client(transport=httpx.MockTransport(platform)) as client,
        pytest.raises(_push.PushRefused),
    ):
        _traces.push(
            LOGIN,
            client,
            list(traces.values()),
            folder="" if mode == "empty" else "Work",
        )
    assert not list((Path.home() / ".cache").rglob("*.jsonl"))
    if mode != "fail":
        assert not platform.sent
    assert platform.deleted == (mode in ("corrupt", "fail"))


def test_list_only_authorized_folder_details():
    """Listing filters authorized folder names and reads only summaries."""
    seen = []

    def handler(request):
        """Return only folder and group metadata from authenticated API endpoints."""
        seen.append(request.url.path)
        assert request.headers["authorization"] == f"Bearer {LOGIN.key}"
        return httpx.Response(
            200,
            json=[
                {"folder_id": "f1", "name": "Work"},
                {"folder_id": "f2", "name": "Other"},
            ]
            if request.url.path.endswith("/trace-folders")
            else {
                "folder_id": "f1",
                "name": "Work",
                "groups": [{"group_id": "g1", "status": "ready"}],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rows = _traces.list_traces(LOGIN, client, folder="Work")
    assert rows[0]["groups"][0]["status"] == "ready"
    assert seen == ["/api/ge/trace-folders", "/api/ge/trace-folders/f1"]


@pytest.mark.parametrize(
    "error",
    [_push.PushRefused("refused"), httpx.ConnectError("offline"), OSError("disk")],
)
def test_partial_upload_names_finalized_group(traces, monkeypatch, error):
    """A failed later upload identifies the completed group for a safe retry."""
    first = next(iter(traces.values()))
    other = first.parent / "other.jsonl"
    other.write_text("{}\n")
    monkeypatch.setattr(
        _traces, "discover_groups", lambda _: [traces, {"other.jsonl": other}]
    )
    sent = []

    def upload(*args, **kwargs):
        """Simulate one finalize success and the next failure."""
        sent.append(args[2])
        if len(sent) == 2:
            raise error
        return {"group_id": "first-group", "status": "uploaded", "lane_count": 2}

    monkeypatch.setattr(_push, "upload_files", upload)
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network"))
        ) as client,
        pytest.raises(_push.PushRefused, match="first-group"),
    ):
        _traces.push(LOGIN, client, [first, other], folder="Work")
    assert len(sent) == 2


def test_upload_refusal_names_group_not_temporary_ordinal(traces):
    """A refusal identifies the trace's lead, never its numbered snapshot."""
    with (
        httpx.Client(
            transport=httpx.MockTransport(Platform(traces, fail=True))
        ) as client,
        pytest.raises(_push.PushRefused, match="lead.jsonl: upload refused"),
    ):
        _traces.push(LOGIN, client, list(traces.values()), folder="Work")


def test_push_masks_environment_secrets_of_any_vendor(traces, monkeypatch):
    """A value too short to mask stays in the text and does not stop the push."""
    secret = "made/up+cloud+value+0123456789"
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", secret)
    monkeypatch.setenv("X_TOKEN", "aaaa")
    lead = next(iter(traces.values()))
    lead.write_text(json.dumps({"message": f"{secret} aaaa"}) + "\n")
    platform = Platform(traces)
    with httpx.Client(transport=httpx.MockTransport(platform)) as client:
        _traces.push(LOGIN, client, list(traces.values()), folder="Work")
    sent = b"".join(platform.sent)
    assert (secret.encode() in sent, b"aaaa" in sent) == (False, True)


@pytest.mark.parametrize(
    ("name", "masked"),
    [
        ("DEPLOY_KEY", True),
        ("client_secret", True),
        ("GH_TOKEN", True),
        ("DbPassword", True),
        ("MY_AUTH_SOCK", False),
        ("MY_APPLICATION_CREDENTIALS", False),
        ("TOKEN_FILE", False),
    ],
)
def test_the_end_of_a_variable_name_says_whether_it_is_masked(
    traces, monkeypatch, name, masked
):
    """Other names often hold a path, which would vanish from the text."""
    value = "/made/up/value-0123456789"
    monkeypatch.setenv(name, value)
    # Compared first, so that a failure never prints this machine's own secrets.
    found = value in _traces.credential_materials()
    assert found is masked


def test_short_provider_credential_still_refuses_staging(traces, monkeypatch):
    """Manual trace uploads refuse unsafe exact masking before sending any request."""
    monkeypatch.setenv("GOOGLE_API_KEY", "tiny")
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network"))
        ) as client,
        pytest.raises(_push.PushRefused, match="safely staged"),
    ):
        _traces.push(LOGIN, client, list(traces.values()), folder="Work")
