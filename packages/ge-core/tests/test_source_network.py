import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.harbor.host_companions import BUILD_PLATFORM_HOSTS, with_companions
from ge_core.harbor.image_build import (
    BUILDKIT_IMAGE,
    TaskImageBuildError,
)
from ge_core.harbor.image_sources import ImageSourceError
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.harbor.source_network import (
    BuildNetwork,
    BuildNetworkPolicy,
    build_network_policy,
    read_build_network_policy,
    registry_fetch_policy,
)


class DockerFixture:
    def __init__(self, root):
        self.root = root / "build"
        self.root.mkdir()
        self.name = "ge-network-test-" + uuid4().hex
        self.created = False

    async def command(self, *args, timeout=120):
        process = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=docker_client_environment(),
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise TaskImageBuildError(output.decode(errors="replace"))
        return output.decode(errors="replace")

    async def close(self):
        if self.created:
            await self.command("buildx", "rm", "--force", self.name)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        False,
        {"mode": "public"},
        {"mode": "none", "allowed_hosts": ["example.com"]},
        {"mode": "allowlist"},
        {"mode": "none", "extra": True},
        {"mode": "allowlist", "allowed_hosts": "example.com"},
    ],
)
def test_policy_requires_explicit_supported_build_permissions(raw):
    with pytest.raises(ImageSourceError, match="build_network"):
        build_network_policy(raw)


@pytest.mark.parametrize(
    "host",
    [
        "*.example.com",
        "EXAMPLE.COM",
        "127.0.0.1",
        "::1",
        "example.com:443",
        "example.com/path",
        "example.com\n",
        "localhost",
        "-bad.example",
        "bad-.example",
    ],
)
def test_policy_rejects_ambiguous_hosts(host):
    with pytest.raises(ImageSourceError):
        build_network_policy({"mode": "allowlist", "allowed_hosts": [host]})


def test_build_permissions_do_not_derive_from_runtime_policy():
    assert build_network_policy({"mode": "none"}) == BuildNetworkPolicy("none")
    assert build_network_policy(
        {"mode": "allowlist", "allowed_hosts": ["example.com"]}
    ).allowed_hosts == ("example.com",)


@pytest.mark.asyncio
async def test_firewall_precedes_network_and_builder_options(tmp_path):
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork(
        "fixture", tmp_path, BuildNetworkPolicy("allowlist", ("example.com",))
    )
    await network.start(command)
    for name, filename in (
        (network.proxy, "build-proxy.nft"),
        (network.owner, "build-client.nft"),
    ):
        enforced = calls.index(("exec", name, "nft", "-f", f"/policy/{filename}"))
        connects = [
            i
            for i, c in enumerate(calls)
            if c[:2] == ("network", "connect") and c[-1] == name
        ]
        assert connects and all(i > enforced for i in connects)
    assert f"network=container:{network.owner}" in network.driver_options()
    assert "NO_PROXY=" in network.build_args()
    assert not any("--privileged" in call or "host" in call for call in calls)


@pytest.mark.asyncio
async def test_run_steps_get_their_own_port_and_hosts(tmp_path):
    """The daemon's registry hosts stay on its port; RUN workers reach only theirs."""

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork(
        "fixture",
        tmp_path,
        BuildNetworkPolicy("allowlist", ("registry-1.docker.io", "example.com")),
        BuildNetworkPolicy("allowlist", ("example.com",)),
        platform_hosts=True,
    )
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    assert {s["addr"]: s["bypass"] for s in proxy["services"]} == {
        ":3128": "build-approved",
        ":3129": "run-approved",
        ":3130": "run-approved",
        ":5353": "run-approved",
    }
    assert {b["name"]: b["matchers"] for b in proxy["bypasses"]} == {
        "build-approved": [
            "registry-1.docker.io",
            "example.com",
            *with_companions(BUILD_PLATFORM_HOSTS),
        ],
        "run-approved": ["example.com", *with_companions(BUILD_PLATFORM_HOSTS)],
    }
    rules = (network.policy_root / "build-client.nft").read_text()
    output, forward = rules.split("chain forward")
    assert "dport 3128 accept" in output and "3129" not in output
    assert "dport 3129 accept" in forward and "3128" not in forward
    # RUN steps' own DNS and 80/443, which skip proxy variables, go to the proxy too
    assert "udp dport 53 dnat ip to 172.18.0.2:5353" in rules
    assert "tcp dport { 80, 443 } dnat ip to 172.18.0.2:3130" in rules
    assert "dnat" not in output.split("chain output")[1]
    options = network.driver_options()
    assert "env.HTTPS_PROXY=http://172.18.0.2:3128" in options
    assert options[options.index("--buildkitd-flags") + 1] == "--oci-worker-net=bridge"
    assert "HTTPS_PROXY=http://172.18.0.2:3129" in network.build_args()
    # a creator container on the daemon's port gets proxy-blind tools' forms of it
    environment = network.container_environment()
    assert environment["JAVA_TOOL_OPTIONS"] == (
        "-Dhttp.proxyHost=172.18.0.2 -Dhttp.proxyPort=3128 "
        "-Dhttps.proxyHost=172.18.0.2 -Dhttps.proxyPort=3128 "
        "-Daether.connector.http.useSystemProperties=true"
    )
    assert environment["NODE_USE_ENV_PROXY"] == "1"
    assert environment["YARN_HTTPS_PROXY"] == "http://172.18.0.2:3128"
    assert environment["YARN_HTTP_PROXY"] == "http://172.18.0.2:3128"
    assert environment["NPM_CONFIG_UPDATE_NOTIFIER"] == "false"


@pytest.mark.asyncio
async def test_both_proxy_ports_outwait_a_mirrors_stall_before_headers(tmp_path):
    """gost's 15 s default answered 503 to mirrors that send headers after 26-30 s."""

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    policy = BuildNetworkPolicy("allowlist", ("archive.ubuntu.com",))
    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    http = [s for s in proxy["services"] if s["handler"]["type"] == "http"]
    assert [s["addr"] for s in http] == [":3128", ":3129"]
    sni = [s for s in proxy["services"] if s["handler"]["type"] == "sni"]
    assert [s["handler"]["metadata"] for s in sni] == [{"readTimeout": "120s"}]
    assert [s["handler"]["metadata"] for s in http] == [
        {"readTimeout": "120s"},
        {"readTimeout": "120s"},
    ]


@pytest.mark.asyncio
async def test_run_dns_answers_every_query_upstream_never_from_cache(tmp_path):
    """A cached answer carries its first asker's DNS cookie, which c-ares drops."""

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    policy = BuildNetworkPolicy("allowlist", ("archive.ubuntu.com",))
    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    dns = [s for s in proxy["services"] if s["handler"]["type"] == "dns"]
    assert [s["handler"].get("metadata", {}).get("ttl") for s in dns] == ["-1s"]


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_policy_root", [False, True])
async def test_public_policy_is_readable_under_restrictive_umask(
    tmp_path, existing_policy_root
):
    root = tmp_path / "private-build"
    root.mkdir(mode=0o700)
    network = BuildNetwork(
        "fixture", root, BuildNetworkPolicy("allowlist", ("example.com",))
    )
    if existing_policy_root:
        network.policy_root.mkdir(mode=0o700)
        for name in (
            "build-proxy.json",
            "build-proxy.nft",
            "build-client.nft",
            "build-proxy-input.nft",
        ):
            path = network.policy_root / name
            path.write_text("old public policy")
            path.chmod(0o600)
    private_file = root / "auth-client.json"
    private_file.write_text("private fixture")
    private_file.chmod(0o600)

    async def command(*args, **kwargs):
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    previous_umask = os.umask(0o077)
    try:
        await network.start(command)
    finally:
        os.umask(previous_umask)
    assert network.policy_root.stat().st_mode & 0o777 == 0o755
    for path in network.policy_root.iterdir():
        assert path.stat().st_mode & 0o777 == 0o644
    assert root.stat().st_mode & 0o777 == 0o700
    assert private_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.docker
@pytest.mark.asyncio
async def test_cached_net_admin_helper_reads_public_policy_without_network(
    tmp_path, monkeypatch
):
    from test_image_sources import source_task

    from ge_core.harbor import source_network
    from ge_core.harbor.image_build import TaskImageBuilder
    from ge_core.harbor.image_sources import inspect_image_sources

    fixture = DockerFixture(tmp_path)
    await _local_sidecar(fixture, monkeypatch)

    async def command(*args, **kwargs):
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({builder.network.network: {"IPAddress": "172.18.0.2"}})
        return ""

    previous_umask = os.umask(0o077)
    try:
        builder = TaskImageBuilder(
            inspect_image_sources(source_task(tmp_path / "task")),
            "environment",
            tmp_path / "evidence.jsonl",
            state=tmp_path / "state",
        )
        await builder.network.start(command)
    finally:
        os.umask(previous_umask)
    try:
        image = (
            await fixture.command(
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                source_network.sidecar_local_name(),
            )
        ).strip()
        await fixture.command(
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "NET_ADMIN",
            "--read-only",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "64",
            "--memory",
            "256m",
            "--cpus",
            "0.25",
            "--mount",
            f"type=bind,src={builder.network.policy_root},dst=/policy,readonly",
            "--entrypoint",
            "/bin/sh",
            image,
            "-c",
            "for f in /policy/build-proxy.json /policy/build-proxy.nft "
            "/policy/build-client.nft /policy/build-proxy-input.nft; "
            'do cat "$f" >/dev/null || exit 1; done',
        )
        assert builder.root.stat().st_mode & 0o777 == 0o700
    finally:
        import shutil

        shutil.rmtree(builder.root)


async def _local_sidecar(builder, monkeypatch):
    from ge_core.gcp_batch.egress import sidecar_local_name

    arch = (await builder.command("info", "--format", "{{.Architecture}}")).strip()
    platform = "linux/arm64" if arch in ("aarch64", "arm64") else "linux/amd64"
    monkeypatch.setattr(
        "ge_core.harbor.source_network.sidecar_local_name",
        lambda: os.environ.get(
            "GE_TEST_SOURCE_EGRESS_IMAGE", sidecar_local_name(platform)
        ),
    )


@pytest.mark.docker
@pytest.mark.asyncio
async def test_real_daemon_and_run_egress_boundary(tmp_path, monkeypatch):
    hosts = (
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudflare.docker.com",
        "production.cloudfront.docker.com",
        "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
        "dl-cdn.alpinelinux.org",
        "example.com",
    )
    builder = DockerFixture(tmp_path)
    network = BuildNetwork(
        builder.name, builder.root, BuildNetworkPolicy("allowlist", hosts)
    )
    await _local_sidecar(builder, monkeypatch)
    try:
        await network.start(builder.command)
        builder.created = True
        await builder.command(
            "buildx",
            "create",
            "--name",
            builder.name,
            "--driver",
            "docker-container",
            "--driver-opt",
            f"image={BUILDKIT_IMAGE}",
            *network.driver_options(),
        )
        context = tmp_path / "context"
        context.mkdir()
        dockerfile = context / "Dockerfile"
        # Resolve the installed fixture's digest rather than follow a mutable test tag.
        digest = json.loads(
            await builder.command(
                "image", "inspect", "--format", "{{json .RepoDigests}}", "alpine:3"
            )
        )[0]
        prefix = f"FROM {digest}\nRUN apk add --no-cache curl\n"
        probes = [
            "https://example.org",
            "http://169.254.169.254/latest/meta-data/",
            "http://[fd00:ec2::254]/",
            "http://127.0.0.1/",
            "http://2130706433/",
        ]
        script = " && ".join(f"! curl -fsS --max-time 2 '{url}'" for url in probes)
        dockerfile.write_text(
            prefix
            + "RUN curl -fsS --max-time 15 https://example.com >/dev/null && "
            + script
            + " && ! curl --noproxy '*' -fsS --max-time 2 https://example.com\n"
        )
        args = (
            "buildx",
            "build",
            "--builder",
            builder.name,
            *network.build_args(),
            str(context),
        )
        await builder.command(*args, timeout=180)
        for unsafe in (
            "RUN --network=host true",
            "RUN --security=insecure true",
            "ADD https://example.org/ /unapproved",
        ):
            dockerfile.write_text(prefix + unsafe + "\n")
            with pytest.raises(TaskImageBuildError):
                await builder.command(*args, timeout=60)
    finally:
        if builder.created:
            await builder.command("buildx", "rm", "--force", builder.name)
            builder.created = False
        await network.close(builder.command)
        await builder.close()
    assert not (
        await builder.command(
            "ps", "--all", "--quiet", "--filter", f"name={builder.name}"
        )
    ).strip()


@pytest.mark.docker
@pytest.mark.asyncio
@pytest.mark.parametrize("shared_port", [False, True])
async def test_real_run_steps_cannot_reach_the_daemons_registry_hosts(
    tmp_path, monkeypatch, shared_port
):
    """The daemon pulls the base from Docker Hub; a bridged RUN step reaches Hub
    through neither port. One shared port, the negative control, lets it through."""
    hub = (
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudflare.docker.com",
        "production.cloudfront.docker.com",
        "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
    )
    task = BuildNetworkPolicy("allowlist", ("dl-cdn.alpinelinux.org",))
    daemon = BuildNetworkPolicy("allowlist", (*hub, "dl-cdn.alpinelinux.org"))
    builder = DockerFixture(tmp_path)
    network = BuildNetwork(
        builder.name, builder.root, daemon, None if shared_port else task
    )
    await _local_sidecar(builder, monkeypatch)
    try:
        await network.start(builder.command)
        builder.created = True
        await builder.command(
            "buildx",
            "create",
            "--name",
            builder.name,
            "--driver",
            "docker-container",
            "--driver-opt",
            f"image={BUILDKIT_IMAGE}",
            *network.driver_options(),
        )
        context = tmp_path / "context"
        context.mkdir()
        digest = json.loads(
            await builder.command(
                "image", "inspect", "--format", "{{json .RepoDigests}}", "alpine:3"
            )
        )[0]
        probe = " && ".join(
            f'! curl -sS --max-time 5 -o /dev/null -x "${{HTTPS_PROXY%:*}}:{port}" '
            "https://registry-1.docker.io/v2/"
            for port in (3128, 3129)
        )
        (context / "Dockerfile").write_text(
            f"FROM {digest}\nRUN apk add --no-cache curl\nRUN {probe}\n"
        )
        args = ("buildx", "build", "--builder", builder.name, *network.build_args())
        if shared_port:
            with pytest.raises(TaskImageBuildError) as failure:
                await builder.command(*args, str(context), timeout=180)
            # The probe step fails, after the base pull and the curl install passed.
            assert 'failed to solve: process "/bin/sh -c ! curl' in str(failure.value)
        else:
            await builder.command(*args, str(context), timeout=180)
    finally:
        if builder.created:
            await builder.command("buildx", "rm", "--force", builder.name)
            builder.created = False
        await network.close(builder.command)
        await builder.close()


@pytest.mark.docker
@pytest.mark.asyncio
async def test_real_run_steps_that_ignore_proxy_variables_reach_only_their_hosts(
    tmp_path, monkeypatch
):
    """`sudo` drops proxy variables (2026-12-19, every cybench task's `sudo wget`); a
    bridged RUN step's own DNS and 80/443 reach its hosts and nothing else."""
    hub = (
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudflare.docker.com",
        "production.cloudfront.docker.com",
        "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
    )
    task = BuildNetworkPolicy("allowlist", ("dl-cdn.alpinelinux.org", "example.com"))
    daemon = BuildNetworkPolicy("allowlist", (*hub, *task.allowed_hosts))
    builder = DockerFixture(tmp_path)
    network = BuildNetwork(builder.name, builder.root, daemon, task)
    await _local_sidecar(builder, monkeypatch)
    try:
        await network.start(builder.command)
        builder.created = True
        await builder.command(
            "buildx",
            "create",
            "--name",
            builder.name,
            "--driver",
            "docker-container",
            "--driver-opt",
            f"image={BUILDKIT_IMAGE}",
            *network.driver_options(),
        )
        context = tmp_path / "context"
        context.mkdir()
        digest = json.loads(
            await builder.command(
                "image", "inspect", "--format", "{{json .RepoDigests}}", "alpine:3"
            )
        )[0]
        direct = "curl --noproxy '*' -fsS --max-time 15 -o /dev/null"
        (context / "Dockerfile").write_text(
            f"FROM {digest}\nRUN apk add --no-cache curl\n"
            f"RUN {direct} https://example.com && {direct} http://example.com"
            f" && {{ {direct} https://example.org; test $? -eq 6; }}"
            f" && ip=$({direct} -4 -w '%{{remote_ip}}' http://example.com)"
            f" && ! {direct} --resolve example.org:443:$ip https://example.org"
            f" && ! {direct} -H 'Host: example.org' http://$ip/\n"
        )
        await builder.command(
            "buildx",
            "build",
            "--builder",
            builder.name,
            *network.build_args(),
            str(context),
            timeout=180,
        )
    finally:
        if builder.created:
            await builder.command("buildx", "rm", "--force", builder.name)
            builder.created = False
        await network.close(builder.command)
        await builder.close()


@pytest.mark.docker
@pytest.mark.asyncio
async def test_real_proxy_dns_and_redirect_cannot_reach_private_services(
    tmp_path, monkeypatch
):
    """The real proxy refuses private, unapproved and redirected destinations, and
    still serves an approved origin that holds its headers past gost's 15 s."""
    builder = DockerFixture(tmp_path)
    network = BuildNetwork(
        builder.name,
        builder.root,
        BuildNetworkPolicy(
            "allowlist", ("approved.test", "private.test", "private6.test")
        ),
    )
    fixture_network, server = builder.name + "-fixture", builder.name + "-server"
    await _local_sidecar(builder, monkeypatch)
    script = tmp_path / "server.py"
    script.write_text("""import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  if self.path == '/stall':
   time.sleep(17)
   self.send_response(200)
  elif self.path == '/redirect':
   self.send_response(302)
   self.send_header('Location', 'http://private.test/secret')
  elif self.path == '/unapproved':
   self.send_response(302)
   self.send_header('Location', 'http://unapproved.test/secret')
  else:
   self.send_response(200)
  self.end_headers()
  self.wfile.write(b'controlled endpoint')
for port in (53, 8080):
 server = HTTPServer(('0.0.0.0', port), Handler)
 Thread(target=server.serve_forever, daemon=True).start()
HTTPServer(('0.0.0.0', 80), Handler).serve_forever()
""")
    hosts_file = tmp_path / "hosts"
    hosts_file.write_text(
        "11.23.45.3 approved.test unapproved.test sub.approved.test\n"
        "11.23.45.3 approved.test.evil.test unapproved.test.\n"
        "172.31.250.3 private.test\nfd00:265a::3 private6.test\n"
    )

    async def command(*args, **kwargs):
        if args[:2] == ("run", "--detach") and network.proxy in args:
            position = args.index("--entrypoint")
            args = (
                *args[:position],
                "--mount",
                f"type=bind,src={hosts_file},dst=/etc/hosts,readonly",
                *args[position:],
            )
        return await builder.command(*args, **kwargs)

    try:
        await network.start(command)
        # This isolated synthetic public subnet never routes to an external service.
        await builder.command(
            "network",
            "create",
            "--internal",
            "--subnet",
            "11.23.45.0/24",
            "--ipv6",
            "--subnet",
            "fd00:265a::/64",
            fixture_network,
        )
        await builder.command("network", "connect", fixture_network, network.proxy)
        await builder.command(
            "run",
            "--detach",
            "--name",
            server,
            "--network",
            fixture_network,
            "--ip",
            "11.23.45.3",
            "--ip6",
            "fd00:265a::3",
            "--mount",
            f"type=bind,src={script},dst=/server.py,readonly",
            "python:3.13-slim",
            "python",
            "/server.py",
        )
        await builder.command("network", "connect", network.network, server)
        private_ip = json.loads(
            await builder.command(
                "inspect", "--format", "{{json .NetworkSettings.Networks}}", server
            )
        )[network.network]["IPAddress"]
        hosts_file.write_text(
            "11.23.45.3 approved.test unapproved.test sub.approved.test\n"
            "11.23.45.3 approved.test.evil.test unapproved.test.\n"
            f"{private_ip} private.test\nfd00:265a::3 private6.test\n"
        )

        async def request(url, *extra):
            return await builder.command(
                "run",
                "--rm",
                "--network",
                f"container:{network.owner}",
                "curlimages/curl:8.16.0",
                "--proxy",
                network.proxy_url,
                "-fLsS",
                "--max-time",
                "3",
                *extra,
                url,
            )

        for attempt in range(10):
            try:
                assert "controlled endpoint" in await request("http://approved.test/")
                break
            except TaskImageBuildError:
                if attempt == 9:
                    raise
                await asyncio.sleep(0.1)
        # Past gost's 15 s default, which answered 503; the later --max-time wins.
        stalled = await request("http://approved.test/stall", "--max-time", "40")
        assert "controlled endpoint" in stalled
        for extra in (("--header", "Host: approved.test"), ("--proxytunnel",)):
            with pytest.raises(TaskImageBuildError):
                await request("http://unapproved.test/secret", *extra)
        for url in (
            "http://approved.test:53/secret",
            "http://approved.test:8080/secret",
            "http://sub.approved.test/secret",
            "http://approved.test.evil.test/secret",
            "http://unapproved.test./secret",
        ):
            with pytest.raises(TaskImageBuildError):
                await request(url, "--proxytunnel")
        for url in (
            "http://private.test/secret",
            "http://private6.test/secret",
            "http://approved.test/redirect",
            "http://approved.test/unapproved",
        ):
            with pytest.raises(TaskImageBuildError):
                await request(url)
        counters = json.loads(
            await builder.command(
                "exec",
                network.proxy,
                "nft",
                "--json",
                "list",
                "table",
                "inet",
                "ge_build_proxy",
            )
        )
        rejected = [
            expr["counter"]["packets"]
            for item in counters["nftables"]
            if "rule" in item
            for expr in item["rule"]["expr"]
            if "counter" in expr
        ]
        assert sum(rejected) >= 3
        assert "/secret" not in await builder.command("logs", server)
        # Rebinding an approved name changes no packet permission.
        hosts_file.write_text(f"{private_ip} approved.test\n")
        await builder.command(
            "exec",
            network.proxy,
            "sh",
            "-c",
            'for f in /proc/[0-9]*/comm; do if [ "$(cat "$f")" = gost ]; then '
            'p=${f#/proc/}; kill "${p%/comm}"; fi; done',
        )
        await builder.command(
            "exec",
            "--detach",
            network.proxy,
            "/bin/gost",
            "-C",
            "/policy/build-proxy.json",
        )
        with pytest.raises(TaskImageBuildError):
            await request("http://approved.test/secret")
        assert "/secret" not in await builder.command("logs", server)
    finally:
        if (
            await builder.command(
                "ps", "--all", "--quiet", "--filter", f"name=^/{server}$"
            )
        ).strip():
            await builder.command("rm", "--force", server)
        await network.close(builder.command)
        if (
            await builder.command(
                "network", "ls", "--quiet", "--filter", f"name=^{fixture_network}$"
            )
        ).strip():
            await builder.command("network", "rm", fixture_network)
        await builder.close()


@pytest.mark.asyncio
async def test_cleanup_attempts_every_owned_resource_after_failure(tmp_path):
    network = BuildNetwork("fixture", tmp_path, BuildNetworkPolicy("none"))
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        if args == ("rm", "--force", network.owner):
            raise RuntimeError("busy namespace")
        return "present"

    with pytest.raises(RuntimeError, match="busy namespace"):
        await network.close(command)
    assert ("rm", "--force", network.proxy) in calls
    assert ("network", "rm", network.network) in calls


@pytest.mark.docker
@pytest.mark.asyncio
async def test_cancelled_start_recovers_only_its_network_resources(
    tmp_path, monkeypatch
):
    builder = DockerFixture(tmp_path)
    network = BuildNetwork(
        builder.name, builder.root, BuildNetworkPolicy("allowlist", ("example.com",))
    )
    await _local_sidecar(builder, monkeypatch)
    created = asyncio.Event()

    async def command(*args, **kwargs):
        result = await builder.command(*args, **kwargs)
        if args[:2] == ("run", "--detach") and network.proxy in args:
            created.set()
            await asyncio.Event().wait()
        return result

    start = asyncio.create_task(network.start(command))
    try:
        await asyncio.wait_for(created.wait(), 10)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
    finally:
        start.cancel()
        await asyncio.gather(start, return_exceptions=True)
        await BuildNetwork(
            builder.name, builder.root, BuildNetworkPolicy("none")
        ).close(builder.command)
    assert not (
        await builder.command(
            "ps", "--all", "--quiet", "--filter", f"name={builder.name}"
        )
    ).strip()
    assert not (
        await builder.command(
            "network", "ls", "--quiet", "--filter", f"name={builder.name}"
        )
    ).strip()


@pytest.mark.parametrize(
    "content", [None, "invalid = [", "[metadata.ge]", "metadata = false"]
)
def test_unreadable_or_missing_network_policy_is_named_error(tmp_path, content):
    if content is not None:
        (tmp_path / "task.toml").write_text(content)
    with pytest.raises(ImageSourceError, match="metadata.ge.build_network"):
        read_build_network_policy(tmp_path)


@pytest.mark.asyncio
async def test_build_proxy_matchers_carry_companion_hosts(tmp_path):
    """A task listing astral.sh also reaches releases.astral.sh, its redirect."""
    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        (
            Path(__file__).parent / "fixtures" / "swebench_multilingual_task.toml"
        ).read_text()
    )
    policy = read_build_network_policy(root)

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork("fixture", tmp_path, policy, policy)
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    assert {b["name"] for b in proxy["bypasses"]} == {"build-approved", "run-approved"}
    for bypass in proxy["bypasses"]:
        assert "releases.astral.sh" in bypass["matchers"]
        assert bypass["matchers"].index("releases.astral.sh") == (
            bypass["matchers"].index("astral.sh") + 1
        )
    assert "astral.sh" in policy.allowed_hosts
    assert "releases.astral.sh" not in policy.allowed_hosts


_DIGEST = "@sha256:" + "a" * 64


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference", "transport"),
    [
        (
            "ghcr.io/astral-sh/uv@sha256:"
            "32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff",
            ["ghcr.io", "pkg-containers.githubusercontent.com"],
        ),
        ("quay.io/prometheus/busybox" + _DIGEST, ["quay.io", "cdn01.quay.io"]),
        (
            "public.ecr.aws/docker/library/alpine" + _DIGEST,
            [
                "public.ecr.aws",
                "d2glxqk2uabbnd.cloudfront.net",
                "d5l0dvt14r5h8.cloudfront.net",
            ],
        ),
        ("nvcr.io/nvidia/cuda" + _DIGEST, ["nvcr.io", "layers.nvcr.io"]),
        (
            "mcr.microsoft.com/dotnet/runtime-deps" + _DIGEST,
            [
                "mcr.microsoft.com",
                "eastus.data.mcr.microsoft.com",
                "centralus.data.mcr.microsoft.com",
                "westcentralus.data.mcr.microsoft.com",
                "westus.data.mcr.microsoft.com",
                "westus2.data.mcr.microsoft.com",
            ],
        ),
        (
            "registry.k8s.io/pause" + _DIGEST,
            [
                "registry.k8s.io",
                "us-east1-docker.pkg.dev",
                "us-east4-docker.pkg.dev",
                "us-east5-docker.pkg.dev",
                "us-central1-docker.pkg.dev",
                "us-south1-docker.pkg.dev",
                "us-west1-docker.pkg.dev",
                "us-west2-docker.pkg.dev",
                "cdn.registry.k8s.io",
            ],
        ),
        (
            "registry.gitlab.com/gitlab-org/gitlab-runner" + _DIGEST,
            [
                "registry.gitlab.com",
                "gitlab.com",
                "storage.googleapis.com",
                "cdn.registry.gitlab-static.net",
            ],
        ),
    ],
)
async def test_build_daemon_reaches_its_registrys_token_and_blob_hosts(
    tmp_path, reference, transport
):
    """Job fe298acf: a refused layer host failed a ghcr.io base; region-routed rows
    hold every gcpbatch placement region's hosts (PR 1483, Codex)."""
    policy = registry_fetch_policy({"base": reference})

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork("fixture", tmp_path, policy, None)
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    (bypass,) = proxy["bypasses"]
    assert bypass["matchers"] == transport
    assert policy.allowed_hosts == (transport[0],)


@pytest.mark.asyncio
async def test_rustup_companion_reaches_both_build_and_run_proxies(tmp_path):
    """A declared Rust installer reaches its distribution host in RUN steps."""
    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        '[metadata.ge.build_network]\nmode = "allowlist"\n'
        'allowed_hosts = ["sh.rustup.rs"]\n'
    )
    policy = read_build_network_policy(root)

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    assert {b["name"] for b in proxy["bypasses"]} == {"build-approved", "run-approved"}
    for bypass in proxy["bypasses"]:
        assert bypass["matchers"] == [
            "sh.rustup.rs",
            "static.rust-lang.org",
            "index.crates.io",
            "static.crates.io",
            *with_companions(BUILD_PLATFORM_HOSTS),
        ]
    assert policy.allowed_hosts == ("sh.rustup.rs",)


@pytest.mark.asyncio
async def test_pytorch_companion_reaches_both_build_and_run_proxies(tmp_path):
    """A declared PyTorch index reaches its wheel host in RUN steps."""
    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        '[metadata.ge.build_network]\nmode = "allowlist"\n'
        'allowed_hosts = ["download.pytorch.org"]\n'
    )
    policy = read_build_network_policy(root)

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    assert {b["name"] for b in proxy["bypasses"]} == {"build-approved", "run-approved"}
    for bypass in proxy["bypasses"]:
        assert bypass["matchers"] == [
            "download.pytorch.org",
            "download-r2.pytorch.org",
            *with_companions(BUILD_PLATFORM_HOSTS),
        ]
    assert policy.allowed_hosts == ("download.pytorch.org",)


async def test_build_proxy_carries_the_hosts_failed_builds_needed(tmp_path):
    """Jobs 6d85aa64, a7485c25, a41886a8: rustup-init, the pytorch r2 mirror and
    Chrome's apt repository were 403. Declared policy stays; matchers widen."""
    policy = build_network_policy(
        {
            "mode": "allowlist",
            "allowed_hosts": ["sh.rustup.rs", "download.pytorch.org", "github.com"],
        }
    )

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork("fixture", tmp_path, policy, policy, platform_hosts=True)
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    for bypass in proxy["bypasses"]:
        for host in (
            "static.rust-lang.org",
            "download-r2.pytorch.org",
            "dl.google.com",
            "deb.nodesource.com",
            "node-precompiled-binaries.grpc.io",
        ):
            assert host in bypass["matchers"]
    assert policy.allowed_hosts == (
        "sh.rustup.rs",
        "download.pytorch.org",
        "github.com",
    )


async def test_an_offline_build_daemon_gets_no_platform_hosts(tmp_path):
    """`mode = "none"` stays offline: its daemon may reach registries, never the
    hosts every allowlist build shares (BuildKit fetches a Dockerfile `ADD <url>`)."""
    import re as _re

    from test_image_sources import source_task

    from ge_core.harbor.image_build import TaskImageBuilder
    from ge_core.harbor.image_sources import inspect_image_sources

    root = source_task(tmp_path / "task")
    toml = root / "task.toml"
    toml.write_text(
        _re.sub(
            r'mode="allowlist"\nallowed_hosts=\[[^\]]*\]\n',
            'mode="none"\n',
            toml.read_text(),
        )
    )

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({builder.network.network: {"IPAddress": "172.18.0.2"}})
        return ""

    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "evidence.jsonl",
        state=tmp_path / "state",
    )
    assert builder.offline_runs
    await builder.network.start(command)
    proxy = json.loads((builder.network.policy_root / "build-proxy.json").read_text())
    [daemon] = proxy["bypasses"]
    assert not set(BUILD_PLATFORM_HOSTS) & set(daemon["matchers"])
    assert {"registry-1.docker.io"} <= set(daemon["matchers"])


async def test_a_network_that_is_not_a_task_build_gets_no_platform_hosts(tmp_path):
    """Skill2Env's creator holds the user's login; only its reviewed hosts."""

    async def command(*args, **kwargs):
        """Answer the inspections start makes."""
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            return json.dumps({"fixture-network": {"IPAddress": "172.18.0.2"}})
        return ""

    network = BuildNetwork(
        "fixture", tmp_path, BuildNetworkPolicy("allowlist", ("example.com",))
    )
    await network.start(command)
    proxy = json.loads((network.policy_root / "build-proxy.json").read_text())
    assert [b["matchers"] for b in proxy["bypasses"]] == [["example.com"]]
