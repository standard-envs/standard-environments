"""Controller storage fences and guest token bootstrap obey production protocols."""

import hashlib
import importlib.util
import io
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed

from ge_orchestrator.runner_cloud_build import GoogleCloudBuild


@pytest.mark.parametrize(
    "controller,accepted",
    [
        ("builder@project-test.iam.gserviceaccount.com", False),
        ("controller@project-test.iam.gserviceaccount.com", True),
        (None, True),
    ],
    ids=["equal-rejected", "distinct-accepted", "unset-accepted"],
)
def test_build_and_controller_explicit_identities_are_distinct(controller, accepted):
    """Build source cannot receive an explicitly selected controller identity."""
    from pydantic import ValidationError

    from ge_core.config import RunnerCloudBuildSettings

    with (
        nullcontext()
        if accepted
        else pytest.raises(
            ValidationError,
            match="controller service account must differ from build service account",
        )
    ):
        config = RunnerCloudBuildSettings(
            project="project-test",
            location="us-east1",
            source_bucket="source-test",
            toolchain_image="registry.test/toolchain@sha256:" + "a" * 64,
            service_account="builder@project-test.iam.gserviceaccount.com",
            controller_service_account=controller,
        )
        assert config.controller_service_account == controller
        assert config.service_account == "builder@project-test.iam.gserviceaccount.com"


@pytest.fixture
def bootstrap():
    """Load the exact immutable-toolchain script without importing selected source."""
    path = (
        Path(__file__).resolve().parents[3]
        / "infra/runner-builder/bootstrap_registry_auth.py"
    )
    spec = importlib.util.spec_from_file_location("trusted_bootstrap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("fault", [None, "empty", "expired", "wrong-type", "timeout"])
def test_bootstrap_uses_only_fixed_metadata_token_and_exact_registry(
    tmp_path, monkeypatch, bootstrap, fault
):
    """Missing/helper-only Docker auth cannot redirect the trusted token request."""
    token = {
        "access_token": "short-lived-build-token",
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    if fault == "empty":
        token["access_token"] = ""
    elif fault == "expired":
        token["expires_in"] = 1
    elif fault == "wrong-type":
        token["token_type"] = "refresh-token"
    calls = []

    def open_token(request, *, timeout):
        """Supply metadata JSON without real metadata or registry requests."""
        assert request.full_url == bootstrap.METADATA_TOKEN
        assert request.get_header("Metadata-flavor") == "Google"
        assert timeout == 20
        calls.append(request)
        if fault == "timeout":
            raise TimeoutError("private-response-not-for-logs")
        return io.BytesIO(json.dumps(token).encode())

    def opener(*handlers):
        """Suppress proxies and refuse redirects on the actual token opener."""
        assert handlers[0].proxies == {}
        assert handlers[1].redirect_request(None, None, None) is None
        return SimpleNamespace(open=open_token)

    monkeypatch.setattr(bootstrap, "build_opener", opener)
    directory = tmp_path / "fresh-docker"
    directory.mkdir(mode=0o700)
    if fault:
        with pytest.raises(
            RuntimeError, match="registry authentication failed"
        ) as error:
            bootstrap.configure("registry.test:443", directory, 1500)
        assert "short-lived" not in str(error.value)
        assert not directory.joinpath("config.json").exists()
    else:
        bootstrap.configure("registry.test:443", directory, 1500)
        config = directory / "config.json"
        assert set(json.loads(config.read_text())["auths"]) == {"registry.test:443"}
        assert config.stat().st_mode & 0o777 == 0o600
    assert len(calls) == 1


class Bucket:
    """Enforce storage generations for immutable source and intent records."""

    def __init__(self):
        """Track active objects and every generation-conditioned API operation."""
        self.objects = {}
        self.calls = []

    def blob(self, name, generation=None):
        """Return independent blob handles as the production storage SDK does."""
        return Blob(self, name, generation)


class Blob:
    """A small storage transport fixture enforces actual precondition semantics."""

    def __init__(self, bucket, name, generation):
        """Bind cleanup handles to an explicitly named immutable generation."""
        self.bucket, self.name = bucket, name
        self.generation = generation
        self.metadata = None

    def reload(self, **kwargs):
        """Expose the generation observed by the production fenced reader."""
        if self.name not in self.bucket.objects:
            raise NotFound("absent")
        data = self.bucket.objects[self.name]
        self.generation, self.metadata = data["generation"], data["metadata"]

    def download_as_bytes(self, *, if_generation_match, **kwargs):
        """Read bytes only if reload's exact generation still exists."""
        assert if_generation_match == self.generation
        self.bucket.calls.append(("download", self.name, if_generation_match))
        return self.bucket.objects[self.name]["bytes"]

    def upload_from_string(self, value, *, if_generation_match, **kwargs):
        """Reject stale intent writers before another create is permitted."""
        generation = self.bucket.objects.get(self.name, {}).get("generation", 0)
        if if_generation_match != generation:
            raise PreconditionFailed("changed")
        self.generation = generation + 1
        self.bucket.objects[self.name] = {
            "generation": self.generation,
            "metadata": self.metadata,
            "bytes": value.encode(),
        }
        self.bucket.calls.append(("upload", self.name, if_generation_match))

    def upload_from_filename(self, path, **kwargs):
        """Source uploads enforce the same create-only storage precondition."""
        self.upload_from_string(Path(path).read_text(), **kwargs)

    def delete(self, *, if_generation_match, **kwargs):
        """A replacement generation is never erased by cleanup of an older build."""
        self.bucket.calls.append(("delete", self.name, if_generation_match))
        if self.name not in self.bucket.objects:
            raise NotFound("absent")
        if self.bucket.objects[self.name]["generation"] != if_generation_match:
            raise PreconditionFailed("replacement")
        del self.bucket.objects[self.name]


async def test_storage_intent_and_cleanup_are_generation_fenced(tmp_path):
    """Crash/retry checkpoints use real transport methods with storage preconditions."""
    client = object.__new__(GoogleCloudBuild)
    client.bucket = Bucket()
    assert await client.load_intent("intent") is None
    intent = await client.save_intent("intent", {"phase": "submitting"}, 0)
    assert intent.generation == 1
    assert (await client.load_intent("intent")).data == intent.data
    with pytest.raises(RuntimeError, match="changed concurrently"):
        await client.save_intent("intent", {"phase": "submitting"}, 0)
    archive = tmp_path / "source.tar.gz"
    archive.write_text("authorized")
    assert await client.upload_source("source", archive) == "1"
    assert await client.upload_source("source", archive) == "1"
    archive.write_text("other objects")
    with pytest.raises(RuntimeError, match="generation differs"):
        await client.upload_source("source", archive)
    client.bucket.objects["source"]["generation"] = 2
    with pytest.raises(PreconditionFailed):
        await client.delete_source("source", "1")
    assert "source" in client.bucket.objects
    assert client.bucket.calls[-1] == ("delete", "source", 1)


async def test_upload_source_streams_its_digest(tmp_path, monkeypatch):
    """The upload digest is read in chunks, never as one whole-file read."""
    client = object.__new__(GoogleCloudBuild)
    client.bucket = Bucket()
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(b"authorized")
    original = Path.read_bytes

    def read_bytes(self):
        """Refuse a whole read of the source archive."""
        if self == archive:
            raise AssertionError("source archive read whole into memory")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert await client.upload_source("source", archive) == "1"
    digest = hashlib.sha256(b"authorized").hexdigest()
    assert client.bucket.objects["source"]["metadata"] == {"sha256": digest}


@pytest.mark.parametrize("status", [200, 302, 401, 429, 500])
async def test_authenticated_rest_is_bounded_and_never_redirects(status):
    """HTTP faults retry without exposing response contents or credentials."""
    client = object.__new__(GoogleCloudBuild)
    client.url = "https://cloudbuild.googleapis.com/v1/projects/project/locations/us-east1/builds"
    calls = []

    def request(method, url, **kwargs):
        """Capture the authenticated transport call with realistic service JSON."""
        calls.append((method, url, kwargs))
        return SimpleNamespace(status_code=status, json=lambda: {"id": "accepted"})

    client.session = SimpleNamespace(request=request)
    if status == 200:
        assert await client.request("GET", "/accepted") == {"id": "accepted"}
    else:
        with pytest.raises(RuntimeError, match="API request failed"):
            await client.request("GET", "/accepted")
    assert calls[0][2] == {"timeout": 20, "allow_redirects": False}


def test_bootstrap_writes_recipe_and_destination_auth_atomically(
    tmp_path, monkeypatch, bootstrap
):
    """One metadata token configures every actual private build host without helpers."""
    calls = []

    def token(request, *, timeout):
        """Return one bounded build token for the complete atomic Docker config."""
        calls.append(request)
        return io.BytesIO(
            json.dumps(
                {"access_token": "fixture", "token_type": "Bearer", "expires_in": 3600}
            ).encode()
        )

    monkeypatch.setattr(
        bootstrap, "build_opener", lambda *_: SimpleNamespace(open=token)
    )
    bootstrap.configure(
        ["europe-west1-docker.pkg.dev", "us-east1-docker.pkg.dev"], tmp_path, 1500
    )
    result = json.loads((tmp_path / "config.json").read_text())
    assert set(result["auths"]) == {
        "europe-west1-docker.pkg.dev",
        "us-east1-docker.pkg.dev",
    }
    assert len(calls) == 1
    assert (tmp_path / "config.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 409, 429, 499, 500, 503])
async def test_only_definitive_create_rejections_prove_no_build(status):
    """Create rejections differ from uncertain transport and read failures."""
    client = GoogleCloudBuild.__new__(GoogleCloudBuild)
    client.config = SimpleNamespace(project="runner-project")
    client.url = "https://cloudbuild.googleapis.com/v1/projects/runner-project/locations/us-east1/builds"
    client.session = SimpleNamespace(
        request=lambda *args, **kwargs: SimpleNamespace(status_code=status)
    )
    with pytest.raises(RuntimeError) as error:
        await client.create({"steps": []})
    definitive = 400 <= status < 500 and status not in (408, 429, 499)
    assert (type(error.value).__name__ == "BuildRejected") == definitive
    with pytest.raises(RuntimeError) as error:
        await client.get("build-id")
    assert type(error.value).__name__ != "BuildRejected"


def test_controller_uses_short_lived_impersonation_on_existing_vm(monkeypatch):
    """Cloud Build and storage use the controller identity rather than host ADC."""
    import google.auth
    from google.auth import impersonated_credentials
    from google.oauth2.credentials import Credentials

    from ge_core.config import RunnerCloudBuildSettings
    from ge_orchestrator import runner_cloud_build as module

    source = Credentials(token="host-token")
    monkeypatch.setattr(google.auth, "default", lambda **kwargs: (source, "project"))
    observed = []
    monkeypatch.setattr(
        module,
        "AuthorizedSession",
        lambda credentials, **kwargs: observed.append(credentials),
    )
    monkeypatch.setattr(
        module.storage,
        "Client",
        lambda **kwargs: SimpleNamespace(
            bucket=lambda name: name, credentials=kwargs["credentials"]
        ),
    )
    target = "ge-runner-controller@project-test.iam.gserviceaccount.com"
    config = RunnerCloudBuildSettings(
        project="project-test",
        location="us-east1",
        source_bucket="source-test",
        toolchain_image="registry.test/toolchain@sha256:" + "a" * 64,
        service_account="builder@project-test.iam.gserviceaccount.com",
        controller_service_account=target,
    )
    client = GoogleCloudBuild(config)
    assert isinstance(observed[0], impersonated_credentials.Credentials)
    assert observed[0]._target_principal == target
    assert client.storage.credentials is observed[0]
