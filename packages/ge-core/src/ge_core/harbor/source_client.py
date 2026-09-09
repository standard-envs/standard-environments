"""Keep task-selected registry authentication inside the build network boundary."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from ge_core.harbor.provider_liveness import docker_client_environment


async def build_client_environment(
    root: Path, registry_hosts: tuple[str, ...] = ()
) -> dict[str, str]:
    transport = root / "docker-transport.json"
    config = root / "docker-client"
    if transport.exists():
        environment = json.loads(transport.read_text(encoding="utf-8"))
    else:
        inherited = docker_client_environment()
        process = await asyncio.create_subprocess_exec(
            "docker",
            "context",
            "inspect",
            "--format",
            "{{json .}}",
            env=inherited,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 10)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise RuntimeError("cannot resolve trusted Docker daemon transport")
        context = json.loads(output)
        endpoint = context["Endpoints"]["docker"]
        environment = {
            "PATH": inherited.get("PATH", os.defpath),
            "DOCKER_HOST": endpoint["Host"],
        }
        for key in ("DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            if key in inherited:
                environment[key] = inherited[key]
        if context.get("TLSMaterial", {}).get("docker"):
            environment["DOCKER_TLS"] = "1"
            environment["DOCKER_CERT_PATH"] = str(
                Path(context["Storage"]["TLSPath"]) / "docker"
            )
            if endpoint.get("SkipTLSVerify", False):
                environment.pop("DOCKER_TLS_VERIFY", None)
            else:
                environment["DOCKER_TLS_VERIFY"] = "1"
        original = Path(inherited.get("DOCKER_CONFIG", str(Path.home() / ".docker")))
        extra = []
        settings = {}
        if (original / "config.json").is_file():
            settings = json.loads(
                (original / "config.json").read_text(encoding="utf-8")
            )
            extra = settings.get("cliPluginsExtraDirs", [])
        if not isinstance(extra, list) or any(not isinstance(p, str) for p in extra):
            raise RuntimeError("invalid trusted Docker CLI plugin configuration")
        config.mkdir(mode=0o700, exist_ok=True)
        (config / "config.json").write_text(
            json.dumps(
                scoped_registry_config(settings, registry_hosts)
                | {
                    "cliPluginsExtraDirs": [str(original / "cli-plugins"), *extra],
                }
            ),
            encoding="utf-8",
        )
        transport.write_text(json.dumps(environment), encoding="utf-8")
    return environment | {
        "DOCKER_CONFIG": str(config),
        "BUILDKIT_NO_CLIENT_TOKEN": "true",
    }


def scoped_registry_config(settings: dict, registry_hosts: tuple[str, ...]) -> dict:
    hosts = set(registry_hosts)
    auths = {
        host: value
        for host, value in settings.get("auths", {}).items()
        if host in hosts
    }
    helpers = {
        host: value
        for host, value in settings.get("credHelpers", {}).items()
        if host in hosts
    }
    if settings.get("credsStore"):
        for host in hosts:
            helpers.setdefault(host, settings["credsStore"])
    return {"auths": auths, "credHelpers": helpers}
