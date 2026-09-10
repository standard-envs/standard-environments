import asyncio
import base64
import json
from uuid import uuid4

import pytest
from test_image_sources import source_task
from test_source_registry_identity import docker

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor.image_build import TaskImageBuilder, TaskImageBuildError
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.source_client import (
    _gcp_access_token,
    build_client_environment,
    refresh_gcp_registry_auth,
    scoped_registry_config,
)
from ge_core.ports.runner import JobSpec


def test_registry_auth_is_scoped_to_platform_approved_dependency_hosts():
    settings = {
        "auths": {
            "trusted.test": {"auth": "synthetic"},
            "unrelated.test": {"auth": "excluded"},
        },
        "credHelpers": {"trusted.test": "gcloud", "unrelated.test": "excluded"},
        "credsStore": "desktop",
        "proxies": {"default": {"httpProxy": "http://untrusted.test"}},
    }
    assert scoped_registry_config(settings, ("trusted.test", "second.test")) == {
        "auths": {"trusted.test": {"auth": "synthetic"}},
        "credHelpers": {"trusted.test": "gcloud", "second.test": "desktop"},
    }
    assert scoped_registry_config(settings, ()) == {"auths": {}, "credHelpers": {}}


@pytest.mark.parametrize("grant", [None, "trusted.test"])
def test_task_kwargs_cannot_expand_trusted_registry_credentials(tmp_path, grant):
    runner = LocalHarborRunner(
        work_dir=tmp_path,
        source_image_builds=True,
        source_build_registry_hosts=["trusted.test"],
        source_build_gcp_registry_host=grant,
        source_build_registry_token_path=grant,
    )
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "environment": {
                "kwargs": {
                    "source_build_registry_hosts": ["evil.test"],
                    "source_build_gcp_registry_host": "evil.test",
                    "source_build_registry_token_path": "/attacker/token.json",
                }
            }
        },
    )
    config = runner._render_config(spec)
    assert config["environment"]["kwargs"]["source_build_registry_hosts"] == [
        "trusted.test"
    ]

    assert config["environment"]["kwargs"]["source_build_gcp_registry_host"] == grant
    assert config["environment"]["kwargs"]["source_build_registry_token_path"] == grant


async def test_gcp_auth_refresh_rotates_only_the_granted_private_token(
    tmp_path, monkeypatch
):
    private = tmp_path / "docker-client"
    private.mkdir()
    config = private / "config.json"
    config.write_text(
        json.dumps(
            {
                "auths": {"trusted.test": {"auth": "expired"}},
                "credHelpers": {"trusted.test": "stale-helper"},
            }
        )
    )
    tokens = iter(("fresh-first", "fresh-later"))
    monkeypatch.setattr(
        "ge_core.harbor.source_client._gcp_access_token", lambda: next(tokens)
    )
    await refresh_gcp_registry_auth(tmp_path, None)
    assert "expired" in config.read_text()
    for expected in ("fresh-first", "fresh-later"):
        await refresh_gcp_registry_auth(tmp_path, "trusted.test")
        actual = json.loads(config.read_text())
        assert set(actual["auths"]) == {"trusted.test"}
        assert base64.b64decode(actual["auths"]["trusted.test"]["auth"]).decode() == (
            "oauth2accesstoken:" + expected
        )
        assert actual["credHelpers"] == {}
    assert config.stat().st_mode & 0o777 == 0o600


async def test_every_recipe_refreshes_gcp_auth_before_starting_buildx(
    tmp_path, monkeypatch
):
    root = source_task(tmp_path / "task")
    sources = inspect_image_sources(root)
    builder = TaskImageBuilder(
        sources,
        "environment",
        tmp_path / "receipt.jsonl",
        registry_hosts=("docker.io",),
        gcp_registry_host="docker.io",
    )
    calls = []

    async def environment(*args):
        return {}

    async def refresh(*args):
        calls.append(("refresh", args[1]))

    class Process:
        returncode = 0
        stdout = None

        async def read(self, size):
            return b""

        async def wait(self):
            return 0

    async def spawn(*args, **kwargs):
        calls.append(("docker", args[1:3]))
        process = Process()
        process.stdout = process
        return process

    monkeypatch.setattr(
        "ge_core.harbor.image_build.build_client_environment", environment
    )
    monkeypatch.setattr("ge_core.harbor.image_build.refresh_gcp_registry_auth", refresh)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await builder.command("buildx", "create")
    await builder.command("buildx", "build")
    await builder.command("buildx", "build")
    assert calls == [
        ("docker", ("buildx", "create")),
        ("refresh", "docker.io"),
        ("docker", ("buildx", "build")),
        ("refresh", "docker.io"),
        ("docker", ("buildx", "build")),
    ]
    await builder.close()


@pytest.mark.parametrize("grant", [None, "unrelated.test"])
def test_gcp_refresh_grant_cannot_exceed_scoped_dependency_hosts(tmp_path, grant):
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "receipt.jsonl",
        registry_hosts=("docker.io",),
        gcp_registry_host=grant,
        state=tmp_path / "state",
    )
    assert builder.gcp_registry_host is None


@pytest.mark.docker
async def test_registry_token_realm_cannot_reach_host_loopback(tmp_path, monkeypatch):
    hits = []

    async def token(reader, writer):
        try:
            hits.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3))
            payload = b'{"token":"synthetic"}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    endpoint = await asyncio.start_server(token, "127.0.0.1", 0)
    port = endpoint.sockets[0].getsockname()[1]
    identity = uuid4().hex
    network, registry = "ge-auth-network-" + identity, "ge-auth-registry-" + identity
    created_network = created_registry = False
    script = tmp_path / "registry.py"
    script.write_text(f"""from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  self.log_message("realm-issued")
  self.send_response(401)
  self.send_header('WWW-Authenticate', 'Bearer realm="http://127.0.0.1:{port}/token",service="registry.test",scope="repository:fixture:pull"')
  self.end_headers()
 do_HEAD = do_GET
HTTPServer(('0.0.0.0', 80), Handler).serve_forever()
""")
    config = tmp_path / "buildkit.toml"
    config.write_text('[registry."registry.test"]\nhttp=true\n')
    try:
        await docker(
            "network", "create", "--internal", "--subnet", "11.23.47.0/24", network
        )
        created_network = True
        await docker(
            "run",
            "--detach",
            "--name",
            registry,
            "--network",
            network,
            "--ip",
            "11.23.47.3",
            "--network-alias",
            "registry.test",
            "--mount",
            f"type=bind,src={script},dst=/registry.py,readonly",
            "python:3.13-slim",
            "python",
            "/registry.py",
        )
        created_registry = True
        for disable_client_tokens in (False, True):
            hits.clear()
            root = source_task(tmp_path / str(disable_client_tokens), approved=False)
            task = root / "task.toml"
            task.write_text(
                task.read_text().replace(
                    "allowed_hosts=[", 'allowed_hosts=["registry.test",'
                )
                + '\n[metadata.ge.source_images]\n"approved-base:latest"='
                + '"registry.test/fixture@sha256:'
                + "a" * 64
                + '"\n'
            )
            (root / "environment/Dockerfile").write_text("FROM approved-base:latest\n")
            builder = TaskImageBuilder(
                inspect_image_sources(root),
                "environment",
                tmp_path / f"{disable_client_tokens}.jsonl",
            )
            original = builder.command

            async def controlled_registry(
                *args, _original=original, _builder=builder, **kwargs
            ):
                if args[:2] == ("buildx", "create"):
                    await _original(
                        "network", "connect", network, _builder.network.proxy
                    )
                    args = (*args, "--buildkitd-config", str(config))
                return await _original(*args, **kwargs)

            async def client_environment(
                path, registry_hosts=(), disabled=disable_client_tokens
            ):
                environment = await build_client_environment(path, registry_hosts)
                environment["BUILDKIT_NO_CLIENT_TOKEN"] = str(disabled).lower()
                return environment

            monkeypatch.setattr(builder, "command", controlled_registry)
            monkeypatch.setattr(
                "ge_core.harbor.image_build.build_client_environment",
                client_environment,
            )
            issued_before = (await docker("logs", registry)).count("realm-issued")
            try:
                with pytest.raises(TaskImageBuildError):
                    await builder.build(40)
                assert (await docker("logs", registry)).count(
                    "realm-issued"
                ) > issued_before
                if disable_client_tokens:
                    assert not hits
                else:
                    assert hits, "positive control must reach the host token server"
                assert (
                    json.loads(
                        (builder.root / "docker-client/config.json").read_text()
                    )["auths"]
                    == {}
                )
            finally:
                await builder.close()
    finally:
        endpoint.close()
        await endpoint.wait_closed()
        if created_registry:
            await docker("rm", "--force", registry)
        if created_network:
            await docker("network", "rm", network)


@pytest.mark.parametrize("status", [200, 302])
def test_metadata_refresh_uses_fixed_transport_and_rejects_redirects(
    monkeypatch, status
):
    calls = []

    class Connection:
        def __init__(self, host, timeout):
            calls.append((host, timeout))

        def request(self, method, path, headers):
            calls.append((method, path, headers))

        def getresponse(self):
            return self

        def read(self, size):
            return b'{"access_token":"synthetic"}'

        def close(self):
            calls.append("closed")

    Connection.status = status
    monkeypatch.setattr(
        "ge_core.harbor.source_client.http.client.HTTPConnection", Connection
    )
    monkeypatch.setenv("HTTP_PROXY", "http://untrusted.test")
    if status == 200:
        assert _gcp_access_token() == "synthetic"
    else:
        with pytest.raises(
            RuntimeError, match="cannot refresh GCP registry authentication"
        ):
            _gcp_access_token()
    assert calls == [
        ("metadata", 10),
        (
            "GET",
            "/computeMetadata/v1/instance/service-accounts/default/token",
            {"Metadata-Flavor": "Google"},
        ),
        "closed",
    ]


async def test_each_build_imports_current_channel_token_without_cloud_environment(
    tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from ge_core.aws_batch.registry_credentials import PullToken
    from ge_core.source_token_channel import SourceTokenChannel

    value = "first"

    async def mint():
        return PullToken(value, datetime.now(UTC) + timedelta(hours=1))

    async with SourceTokenChannel("docker.io", mint) as channel:
        builder = TaskImageBuilder(
            inspect_image_sources(source_task(tmp_path / "task")),
            "environment",
            tmp_path / "receipt.jsonl",
            state=tmp_path / "state",
            registry_hosts=("docker.io",),
            registry_token_path=str(channel.path),
        )
        private = builder.root / "docker-client"
        private.mkdir()
        (private / "config.json").write_text(json.dumps({"auths": {}}))
        seen = []

        async def environment(*_):
            return {"DOCKER_CONFIG": str(private), "BUILDKIT_NO_CLIENT_TOKEN": "true"}

        class Process:
            returncode = 0
            stdout = None

            async def read(self, size):
                return b""

            async def wait(self):
                return 0

        async def spawn(*args, **kwargs):
            settings = json.loads((private / "config.json").read_text())
            seen.append(
                base64.b64decode(settings["auths"]["docker.io"]["auth"]).decode()
            )
            assert not any(key.startswith("AWS_") for key in kwargs["env"])
            assert kwargs["env"]["BUILDKIT_NO_CLIENT_TOKEN"] == "true"
            process = Process()
            process.stdout = process
            return process

        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-forward")
        monkeypatch.setattr(
            "ge_core.harbor.image_build.build_client_environment", environment
        )
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        await builder.command("buildx", "build")
        value = "rotated"
        await channel._refresh()
        await builder.command("buildx", "build")
        assert seen == ["oauth2accesstoken:first", "oauth2accesstoken:rotated"]
        assert "rotated" not in builder.evidence.read_text()
