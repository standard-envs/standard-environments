import asyncio
import json
from uuid import uuid4

import pytest
from test_image_sources import source_task
from test_source_registry_identity import docker

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor.image_build import TaskImageBuilder, TaskImageBuildError
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.source_client import (
    build_client_environment,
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


def test_task_kwargs_cannot_expand_trusted_registry_credentials(tmp_path):
    runner = LocalHarborRunner(
        work_dir=tmp_path,
        source_image_builds=True,
        source_build_registry_hosts=["trusted.test"],
    )
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "environment": {"kwargs": {"source_build_registry_hosts": ["evil.test"]}}
        },
    )
    config = runner._render_config(spec)
    assert config["environment"]["kwargs"]["source_build_registry_hosts"] == [
        "trusted.test"
    ]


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
