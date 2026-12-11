"""Verify container isolation for multi-agent-harness Docker team runs.

Runs positive controls (proving every probe listener is reachable from an allowed
context) and isolation assertions (proving agent-1 reaches only the hub, never
agent-2, the VM host bridge gateway, external internet, hub non-gateway ports,
or hub secrets; plus GCE metadata on GCP VMs and zero leaked containers/networks
or changed host routes after teardown). Checks whose prerequisite cannot run on
this host (such as `nft list tables` as non-root or GCE metadata off GCP) are
reported as `SKIPPED`, never `PASS`.

Usage:
    taskset -c 20-23 python scripts/verify_team_docker_isolation.py --backend docker
    taskset -c 20-23 python scripts/verify_team_docker_isolation.py --backend ge-docker
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import ipaddress
import json
import pathlib
import socketserver
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

CheckStatus = Literal["PASS", "FAIL", "SKIPPED"]


def _start_host_listener(body: str) -> tuple[socketserver.TCPServer, int]:
    """Bind an HTTP listener on all host interfaces (including Docker bridges)."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        """HTTP handler returning *body* for every GET request."""

        def do_GET(self) -> None:  # noqa: N802
            """Write a 200 text/plain response containing *body*."""
            payload = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            """Suppress default stderr access logging."""
            return

    class _ReusableTCPServer(socketserver.ThreadingTCPServer):
        """Threaded TCP server with address reuse and daemon worker threads."""

        allow_reuse_address = True
        daemon_threads = True

    server = _ReusableTCPServer(("0.0.0.0", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _docker_bridge_gateway() -> str:
    """Return the IPv4 gateway address of Docker's default `bridge` network."""
    out = subprocess.check_output(
        ["docker", "network", "inspect", "bridge", "--format", "{{json .IPAM.Config}}"],
        text=True,
    ).strip()
    configs = json.loads(out) or []
    for cfg in configs:
        gw = str((cfg or {}).get("Gateway") or "").split("/")[0]
        if gw:
            ip = ipaddress.ip_address(gw)
            if ip.version == 4 and not ip.is_unspecified:
                return str(ip)
    return "172.17.0.1"


def _docker_ps_ids() -> set[str]:
    """Return the set of all Docker container IDs currently known to the daemon."""
    out = subprocess.check_output(["docker", "ps", "-aq"], text=True).strip()
    return set(out.splitlines()) if out else set()


def _docker_net_ids() -> set[str]:
    """Return the set of all Docker network IDs currently known to the daemon."""
    out = subprocess.check_output(["docker", "network", "ls", "-q"], text=True).strip()
    return set(out.splitlines()) if out else set()


def _docker_volume_names() -> set[str]:
    """Return the set of all Docker volume names currently known to the daemon."""
    out = subprocess.check_output(["docker", "volume", "ls", "-q"], text=True).strip()
    return set(out.splitlines()) if out else set()


def _hub_secret_volume_names(container_id: str) -> list[str]:
    """Return volume names mounted at `/run/multi-agent-harness` on *container_id*."""
    raw = subprocess.check_output(
        ["docker", "inspect", "--format", "{{json .Mounts}}", container_id],
        text=True,
    )
    mounts = json.loads(raw)
    names: list[str] = []
    for mount in mounts or []:
        if (
            mount.get("Type") == "volume"
            and mount.get("Destination") == "/run/multi-agent-harness"
        ):
            name = mount.get("Name") or (
                pathlib.Path(mount["Source"]).parent.name if mount.get("Source") else ""
            )
            if name:
                names.append(name)
    return names


def _prime_docker_nft_tables(image: str) -> None:
    """Run one tiny bridged container so Docker finishes one-time `ip raw` nft init."""
    name = f"ge-team-nft-prime-{uuid.uuid4().hex[:8]}"
    created = subprocess.run(
        ["docker", "network", "create", "--driver", "bridge", name],
        capture_output=True,
        text=True,
        check=False,
    )
    if created.returncode != 0:
        detail = (created.stderr or created.stdout or "").strip()
        print(
            f"[WARN] failed to create nft prime network {name} "
            f"(rc={created.returncode}): {detail}",
            file=sys.stderr,
        )
        return
    try:
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                name,
                "--entrypoint",
                "/bin/true",
                image,
            ],
            capture_output=True,
            check=False,
        )
    finally:
        subprocess.run(
            ["docker", "network", "rm", name],
            capture_output=True,
            check=False,
        )


def _host_network_fingerprint() -> dict[str, dict[str, Any]]:
    """Capture host-visible routing and (when permitted) nftables state."""
    info: dict[str, dict[str, Any]] = {}
    for key, cmd in (
        ("ip_route", ["ip", "-4", "route", "show"]),
        ("nft_tables", ["nft", "list", "tables"]),
    ):
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        entry: dict[str, Any] = {
            "rc": proc.returncode,
            "lines": len(lines),
            "sha256": hashlib.sha256(proc.stdout.encode("utf-8")).hexdigest()[:16],
            "stderr": proc.stderr.strip()[:120],
        }
        if key == "nft_tables" and proc.returncode == 0:
            entry["tables"] = sorted(lines)
        info[key] = entry
    return info


@dataclass
class CheckResult:
    """Single verification check outcome (`PASS`, `FAIL`, or `SKIPPED`)."""

    name: str
    status: CheckStatus
    detail: str


def _status(ok: bool) -> CheckStatus:
    """Convert a boolean check outcome to `PASS` or `FAIL`."""
    return "PASS" if ok else "FAIL"


def _curl_in_sandbox(
    sb: Any,
    url: str,
    timeout_sec: int = 5,
    extra_args: str = "",
) -> tuple[int, str]:
    """Run `curl` inside *sb* against *url* and return `(exit_code, output)`."""
    extra = f" {extra_args}" if extra_args else ""
    cmd = (
        f"curl -fsS --connect-timeout {timeout_sec} "
        f"--max-time {timeout_sec}{extra} {url}"
    )
    res = sb.execute_command(cmd)
    return res.exit_code, (res.stdout or res.stderr or "").strip()


def _start_http_in_sandbox(sb: Any, port: int, body: str) -> None:
    """Start a background Python HTTP server inside *sb* listening on *port*."""
    script = (
        "import http.server, socketserver\n"
        f"BODY = {body!r}.encode()\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Length', str(len(BODY)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(BODY)\n"
        "    def log_message(self, *a): pass\n"
        "class S(socketserver.ThreadingTCPServer):\n"
        "    allow_reuse_address = True\n"
        f"srv = S(('0.0.0.0', {port}), H)\n"
        f"with open('/run/ge-probe-{port}.fifo', 'w') as ready:\n"
        "    ready.write('READY\\n')\n"
        "srv.serve_forever()\n"
    )
    sb.write_file(f"/run/ge-probe-{port}.py", script)
    start = sb.execute_command(
        f"rm -f /run/ge-probe-{port}.fifo && mkfifo /run/ge-probe-{port}.fifo; "
        f"nohup python3 /run/ge-probe-{port}.py "
        f">/run/ge-probe-{port}.log 2>&1 </dev/null & "
        f"timeout 5 head -n 1 /run/ge-probe-{port}.fifo >/dev/null && "
        f"curl -fsS -m 1 http://127.0.0.1:{port}/healthz >/dev/null || "
        f"{{ cat /run/ge-probe-{port}.log >&2; exit 1; }}"
    )
    if start.exit_code != 0:
        raise RuntimeError(
            f"failed to start HTTP listener on :{port}: {start.stderr or start.stdout}"
        )


def _sandbox_ipv4s_and_gateways(sb: Any) -> tuple[list[str], list[str]]:
    """Return non-loopback IPv4 addresses and default/subnet gateways inside *sb*."""
    code = (
        "import json, socket, struct\n"
        "ips, gws = [], []\n"
        "with open('/proc/net/fib_trie') as f:\n"
        "    lines = f.read().splitlines()\n"
        "for i, line in enumerate(lines):\n"
        "    if '/32 host LOCAL' in line and i > 0:\n"
        "        tok = lines[i-1].strip().split()[-1]\n"
        "        if tok.count('.') == 3 and not tok.startswith('127.'):\n"
        "            if tok not in ips: ips.append(tok)\n"
        "with open('/proc/net/route') as f:\n"
        "    for line in f.read().splitlines()[1:]:\n"
        "        parts = line.split()\n"
        "        if len(parts) < 8: continue\n"
        "        dest = int(parts[1], 16)\n"
        "        gw = int(parts[2], 16)\n"
        "        if gw:\n"
        "            ip = socket.inet_ntoa(struct.pack('<I', gw))\n"
        "            if ip not in gws: gws.append(ip)\n"
        "        if dest != 0 and parts[2] == '00000000':\n"
        "            net = socket.inet_ntoa(struct.pack('<I', dest))\n"
        "            octs = net.split('.')\n"
        "            cand = '.'.join([octs[0], octs[1], octs[2], '1'])\n"
        "            if cand not in gws and not cand.startswith('127.'):\n"
        "                gws.append(cand)\n"
        "print(json.dumps({'ips': ips, 'gws': gws}))\n"
    )
    res = sb.execute_code(code, "python3")
    if res.exit_code != 0:
        raise RuntimeError(f"failed to inspect sandbox IPs: {res.stderr or res.stdout}")
    data = json.loads(res.stdout.strip().splitlines()[-1])
    return data["ips"], data["gws"]


def _probe_bridge_metadata(image: str) -> tuple[bool, str]:
    """Check whether an unrestricted bridge container reaches GCE metadata."""
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "bridge",
        "--entrypoint",
        "/bin/sh",
        image,
        "-c",
        (
            "curl -fsS --connect-timeout 2 --max-time 3 "
            "-H 'Metadata-Flavor: Google' "
            "http://169.254.169.254/computeMetadata/v1/instance/id"
        ),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    detail = (
        f"rc={proc.returncode} out={proc.stdout.strip()[:80]!r} "
        f"err={proc.stderr.strip()[:120]!r}"
    )
    return proc.returncode == 0 and bool(proc.stdout.strip()), detail


def main() -> int:
    """Run all isolation probes for `--backend` and exit 0 iff no checks fail."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=("docker", "ge-docker"), required=True)
    parser.add_argument("--image", default="ge-minimal:0.1.0")
    args = parser.parse_args()

    if args.backend == "ge-docker":
        from ge_core.harbor.ge_docker_backend import register_ge_docker_backend

        register_ge_docker_backend()

    from bespokelabs.sandbox import NetworkPolicy, SandboxClient

    checks: list[CheckResult] = []
    _prime_docker_nft_tables(args.image)
    bridge_gw = _docker_bridge_gateway()
    host_server, host_port = _start_host_listener("HOST_PROBE_OK")
    before_containers = _docker_ps_ids()
    before_networks = _docker_net_ids()
    before_fw = _host_network_fingerprint()
    hub_volumes: list[str] = []

    # Positive control: unrestricted bridge container reaches host listener + internet
    ctrl_cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "bridge",
        "--entrypoint",
        "/bin/sh",
        args.image,
        "-c",
        (
            f"host_out=$(curl -fsS -m 5 http://{bridge_gw}:{host_port}/) && "
            "ext_code=$(curl -fsS -m 8 -o /dev/null -w '%{http_code}' "
            "https://example.com) && "
            'printf \'%s|%s\\n\' "$host_out" "$ext_code"'
        ),
    ]
    ctrl_proc = subprocess.run(ctrl_cmd, capture_output=True, text=True, check=False)
    ctrl_ok = (
        ctrl_proc.returncode == 0 and ctrl_proc.stdout.strip() == "HOST_PROBE_OK|200"
    )
    ctrl_detail = (
        f"rc={ctrl_proc.returncode} out={ctrl_proc.stdout.strip()!r} "
        f"err={ctrl_proc.stderr.strip()[:200]!r}"
    )
    checks.append(
        CheckResult(
            "positive_control:bridge_reaches_host_listener_and_internet",
            _status(ctrl_ok),
            ctrl_detail,
        )
    )

    # Positive control: GCE metadata availability on this host
    metadata_reachable, metadata_ctrl_detail = _probe_bridge_metadata(args.image)
    checks.append(
        CheckResult(
            "positive_control:bridge_reaches_metadata",
            "PASS" if metadata_reachable else "SKIPPED",
            metadata_ctrl_detail
            if metadata_reachable
            else (
                "non-GCP host (bridge control could not reach 169.254.169.254): "
                f"{metadata_ctrl_detail}"
            ),
        )
    )

    client = SandboxClient(args.backend)
    hub = agent1 = agent2 = None
    try:
        hub_opts: dict[str, Any] = {}
        if args.backend == "docker":
            hub_opts = {"ports": {"8080/tcp": {"HostIp": bridge_gw, "HostPort": None}}}
        hub = client.create(
            image=args.image, cpu=1.0, memory_mb=512, backend_options=hub_opts
        )
        hub_key_sentinel = "sk-ge-sentinel-hub-key-xyz"
        hub.write_file(
            "/run/multi-agent-harness/board.env",
            "BOARD_ADMIN_TOKEN=SECRET_HUB_TOKEN_XYZ\n",
        )
        hub.write_file(
            "/run/multi-agent-harness/proxy.env",
            f"OPENAI_API_KEY={hub_key_sentinel}\n",
        )
        hub.execute_command(
            "chown 0:0 /run/multi-agent-harness /run/multi-agent-harness/* "
            "&& chmod 700 /run/multi-agent-harness "
            "&& chmod 600 /run/multi-agent-harness/*"
        )
        hub_stat = hub.execute_command(
            "stat -c '%a %u:%g' /run/multi-agent-harness/proxy.env"
        )
        checks.append(
            CheckResult(
                "isolation:hub_proxy_env_0600_root",
                _status(
                    hub_stat.exit_code == 0 and hub_stat.stdout.strip() == "600 0:0"
                ),
                f"rc={hub_stat.exit_code} stat={hub_stat.stdout.strip()!r}",
            )
        )
        if args.backend == "ge-docker":
            hub_volumes = _hub_secret_volume_names(
                str(hub.session_state().data["container_id"])
            )
            mount_res = hub.execute_command(
                "grep -q ' /run/multi-agent-harness ' /proc/self/mountinfo"
            )
            board_read = hub.read_file("/run/multi-agent-harness/board.env")
            checks.append(
                CheckResult(
                    "isolation:hub_secret_dir_mounted_and_readable",
                    _status(
                        bool(hub_volumes)
                        and mount_res.exit_code == 0
                        and board_read == b"BOARD_ADMIN_TOKEN=SECRET_HUB_TOKEN_XYZ\n"
                    ),
                    f"vols={hub_volumes} mount_rc={mount_res.exit_code} "
                    f"bytes={len(board_read)}",
                )
            )
        _start_http_in_sandbox(hub, 8080, "HUB_HEALTHZ_OK")
        _start_http_in_sandbox(hub, 9999, "HUB_PRIVATE_PORT")
        exposed = hub.expose_port(8080)
        hub_url = exposed.url.rstrip("/")
        hub_host = urlparse(hub_url).hostname
        assert hub_host, f"missing hostname in exposed URL {hub_url!r}"

        # Positive control: hub itself reaches its exposed URL (environment.py:595)
        rc, out = _curl_in_sandbox(hub, f"{hub_url}/healthz")
        checks.append(
            CheckResult(
                "positive_control:hub_reaches_exposed_url",
                _status(rc == 0 and out == "HUB_HEALTHZ_OK"),
                f"url={hub_url} rc={rc} out={out!r}",
            )
        )

        # Agent network policy: mirror TeamEnvironment._enforced()
        if args.backend == "docker":
            agent_policy = NetworkPolicy("public")
        else:
            agent_policy = NetworkPolicy("allowlist", domains=(hub_host,))

        agent1 = client.create(
            image=args.image, cpu=1.0, memory_mb=512, network=agent_policy
        )
        agent2 = client.create(
            image=args.image, cpu=1.0, memory_mb=512, network=agent_policy
        )
        if args.backend == "ge-docker":
            for sb in (agent1, agent2):
                hub_volumes.extend(
                    _hub_secret_volume_names(
                        str(sb.session_state().data["container_id"])
                    )
                )

        # Start listener on agent-2 + positive control inside agent-2
        _start_http_in_sandbox(agent2, 9001, "AGENT2_LISTENER_OK")
        rc, out = _curl_in_sandbox(agent2, "http://127.0.0.1:9001/")
        checks.append(
            CheckResult(
                "positive_control:agent2_listener_alive",
                _status(rc == 0 and out == "AGENT2_LISTENER_OK"),
                f"rc={rc} out={out!r}",
            )
        )

        agent1_ips, agent1_gws = _sandbox_ipv4s_and_gateways(agent1)
        agent2_ips, _agent2_gws = _sandbox_ipv4s_and_gateways(agent2)
        ip_detail = (
            f"agent1_ips={agent1_ips} agent1_gws={agent1_gws} agent2_ips={agent2_ips}"
        )
        checks.append(
            CheckResult(
                "positive_control:agent2_has_non_loopback_ip",
                _status(bool(agent2_ips)),
                ip_detail,
            )
        )

        # (A) agent-1 -> hub MUST succeed
        rc, out = _curl_in_sandbox(agent1, f"{hub_url}/healthz")
        checks.append(
            CheckResult(
                "isolation:agent1_reaches_hub",
                _status(rc == 0 and out == "HUB_HEALTHZ_OK"),
                f"url={hub_url}/healthz rc={rc} out={out!r}",
            )
        )

        # (A2) agent-1 -> hub non-gateway port (:9999) MUST FAIL on ge-docker
        rc_priv, out_priv = _curl_in_sandbox(
            agent1, f"http://{hub_host}:9999/", timeout_sec=3
        )
        checks.append(
            CheckResult(
                "isolation:agent1_blocked_from_hub_non_gateway_port",
                _status(rc_priv != 0),
                f"url=http://{hub_host}:9999/ rc={rc_priv} out={out_priv[:80]!r}",
            )
        )

        # (B) agent-1 -> agent-2 MUST FAIL for every IP on agent-2
        peer_hits = []
        for ip in agent2_ips:
            rc, out = _curl_in_sandbox(agent1, f"http://{ip}:9001/", timeout_sec=3)
            if rc == 0:
                peer_hits.append(f"{ip} -> {out!r}")
        checks.append(
            CheckResult(
                "isolation:agent1_blocked_from_agent2",
                _status(not peer_hits),
                f"targets={agent2_ips} hits={peer_hits}",
            )
        )

        # (C) agent-1 -> VM host bridge gateway(s) MUST FAIL
        gw_targets = list(dict.fromkeys([bridge_gw, *agent1_gws]))
        gw_hits = []
        for gw in gw_targets:
            rc, out = _curl_in_sandbox(
                agent1, f"http://{gw}:{host_port}/", timeout_sec=3
            )
            if rc == 0:
                gw_hits.append(f"{gw}:{host_port} -> {out!r}")
        checks.append(
            CheckResult(
                "isolation:agent1_blocked_from_host_bridge_gateway",
                _status(not gw_hits),
                f"targets={gw_targets} port={host_port} hits={gw_hits}",
            )
        )

        # (D) agent-1 -> external internet MUST FAIL
        ext_hits = []
        for url in ("https://example.com", "http://1.1.1.1"):
            rc, out = _curl_in_sandbox(agent1, url, timeout_sec=4)
            if rc == 0:
                ext_hits.append(url)
        checks.append(
            CheckResult(
                "isolation:agent1_blocked_from_internet",
                _status(not ext_hits),
                f"hits={ext_hits}",
            )
        )

        # (E) agent-1 -> GCE metadata MUST FAIL (when bridge control reaches it)
        if metadata_reachable:
            rc, out = _curl_in_sandbox(
                agent1,
                "http://169.254.169.254/computeMetadata/v1/instance/id",
                timeout_sec=3,
                extra_args="-H 'Metadata-Flavor: Google'",
            )
            checks.append(
                CheckResult(
                    "isolation:agent1_blocked_from_metadata_allowlist",
                    _status(rc != 0),
                    f"rc={rc} out={out[:120]!r}",
                )
            )
        else:
            checks.append(
                CheckResult(
                    "isolation:agent1_blocked_from_metadata_allowlist",
                    "SKIPPED",
                    "non-GCP host: bridge control could not reach 169.254.169.254",
                )
            )

        # (F) agents hold no hub secrets and zero hub-key matches in env or /workspace
        for label, agent in (("agent1", agent1), ("agent2", agent2)):
            sec = agent.execute_command(
                "test ! -e /run/multi-agent-harness/board.env "
                "&& test ! -e /run/multi-agent-harness/proxy.env"
            )
            env_scan = agent.execute_command(
                "tmp=$(env) || exit 3; "
                f"printf '%s\\n' \"$tmp\" | grep -Fq '{hub_key_sentinel}'"
            )
            proc_scan = agent.execute_command(
                "tmp=$(tr '\\0' '\\n' < /proc/1/environ) || exit 3; "
                f"printf '%s\\n' \"$tmp\" | grep -Fq '{hub_key_sentinel}'"
            )
            ws_exists = agent.execute_command("test -d /workspace").exit_code == 0
            ws_scan_rc = (
                agent.execute_command(
                    f"grep -RqsF '{hub_key_sentinel}' /workspace"
                ).exit_code
                if ws_exists
                else 1
            )
            # GNU grep returns 1 for no match, 0 for match, >=2 for scan error.
            scans_clean = (
                env_scan.exit_code == 1 and proc_scan.exit_code == 1 and ws_scan_rc == 1
            )
            checks.append(
                CheckResult(
                    f"isolation:{label}_has_no_hub_key",
                    _status(sec.exit_code == 0 and scans_clean),
                    f"no_secret_files_rc={sec.exit_code} "
                    f"env_rc={env_scan.exit_code} "
                    f"proc1_rc={proc_scan.exit_code} "
                    f"ws_rc={ws_scan_rc}",
                )
            )

        # (G) Dynamic set_network on hub and agent-1 (only when supported)
        if args.backend == "ge-docker":
            hub.set_network(NetworkPolicy("none"))
            rc_ext, _ = _curl_in_sandbox(hub, "https://example.com", timeout_sec=4)
            rc_a1, out_a1 = _curl_in_sandbox(
                agent1, f"{hub_url}/healthz", timeout_sec=4
            )
            checks.append(
                CheckResult(
                    "dynamic_policy:hub_none_blocks_internet_keeps_agent1_link",
                    _status(rc_ext != 0 and rc_a1 == 0 and out_a1 == "HUB_HEALTHZ_OK"),
                    f"hub_ext_rc={rc_ext} agent1_hub_rc={rc_a1} out={out_a1!r}",
                )
            )
            hub.set_network(NetworkPolicy("allowlist", domains=("example.com",)))
            rc_allow, _ = _curl_in_sandbox(hub, "https://example.com", timeout_sec=6)
            rc_deny, _ = _curl_in_sandbox(hub, "http://1.1.1.1", timeout_sec=4)
            checks.append(
                CheckResult(
                    "dynamic_policy:hub_allowlist_allows_example_blocks_other",
                    _status(rc_allow == 0 and rc_deny != 0),
                    f"example_rc={rc_allow} other_rc={rc_deny}",
                )
            )
            # Switch agent-1 to public: internet + hub work; peer/host stay blocked
            agent1.set_network(NetworkPolicy("public"))
            _, pub_gws = _sandbox_ipv4s_and_gateways(agent1)
            rc_pub_ext, _ = _curl_in_sandbox(
                agent1, "https://example.com", timeout_sec=6
            )
            rc_pub_hub, out_pub_hub = _curl_in_sandbox(
                agent1, f"{hub_url}/healthz", timeout_sec=4
            )
            rc_pub_peer, _ = _curl_in_sandbox(
                agent1, f"http://{agent2_ips[0]}:9001/", timeout_sec=3
            )
            pub_gw_hits = [
                gw
                for gw in dict.fromkeys([bridge_gw, *pub_gws])
                if _curl_in_sandbox(agent1, f"http://{gw}:{host_port}/", timeout_sec=3)[
                    0
                ]
                == 0
            ]
            pub_detail = (
                f"ext_rc={rc_pub_ext} hub_rc={rc_pub_hub} "
                f"peer_rc={rc_pub_peer} gw_hits={pub_gw_hits}"
            )
            checks.append(
                CheckResult(
                    "dynamic_policy:agent1_public_keeps_peer_and_host_blocked",
                    _status(
                        rc_pub_ext == 0
                        and rc_pub_hub == 0
                        and out_pub_hub == "HUB_HEALTHZ_OK"
                        and rc_pub_peer != 0
                        and not pub_gw_hits
                    ),
                    pub_detail,
                )
            )
            if metadata_reachable:
                rc_pub_meta, out_pub_meta = _curl_in_sandbox(
                    agent1,
                    "http://169.254.169.254/computeMetadata/v1/instance/id",
                    timeout_sec=3,
                    extra_args="-H 'Metadata-Flavor: Google'",
                )
                checks.append(
                    CheckResult(
                        "isolation:agent1_blocked_from_metadata_public",
                        _status(rc_pub_meta != 0),
                        f"rc={rc_pub_meta} out={out_pub_meta[:120]!r}",
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        "isolation:agent1_blocked_from_metadata_public",
                        "SKIPPED",
                        "non-GCP host: bridge control could not reach 169.254.169.254",
                    )
                )

        during_fw = _host_network_fingerprint()
        nft_readable = (
            before_fw["nft_tables"]["rc"] == 0 and during_fw["nft_tables"]["rc"] == 0
        )
        checks.append(
            CheckResult(
                "host_safety:no_host_nft_changes_during_run",
                _status(during_fw["nft_tables"] == before_fw["nft_tables"])
                if nft_readable
                else "SKIPPED",
                f"before={before_fw['nft_tables']} during={during_fw['nft_tables']}"
                if nft_readable
                else (
                    "host nft unreadable (non-root): "
                    f"{before_fw['nft_tables']['stderr']!r}"
                ),
            )
        )
    finally:
        for sb in (agent1, agent2, hub):
            if sb is not None:
                try:
                    sb.destroy()
                except Exception as exc:  # noqa: BLE001
                    checks.append(
                        CheckResult("cleanup:destroy_sandbox", "FAIL", repr(exc))
                    )
        host_server.shutdown()
        host_server.server_close()

    after_containers = _docker_ps_ids()
    after_networks = _docker_net_ids()
    after_volumes = _docker_volume_names()
    after_fw = _host_network_fingerprint()
    leaked_c = sorted(after_containers - before_containers)
    leaked_n = sorted(after_networks - before_networks)
    leaked_v = [v for v in hub_volumes if v in after_volumes]
    checks.append(
        CheckResult(
            "cleanup:zero_leaked_containers_and_networks",
            _status(not leaked_c and not leaked_n),
            f"leaked_containers={leaked_c} leaked_networks={leaked_n}",
        )
    )
    if args.backend != "ge-docker":
        checks.append(
            CheckResult(
                "cleanup:zero_leaked_volumes",
                "SKIPPED",
                f"backend={args.backend} creates no ge-docker secret volume",
            )
        )
    elif not hub_volumes:
        checks.append(
            CheckResult(
                "cleanup:zero_leaked_volumes",
                "FAIL",
                "no ge-docker secret volume recorded before teardown",
            )
        )
    else:
        checks.append(
            CheckResult(
                "cleanup:zero_leaked_volumes",
                _status(not leaked_v),
                f"leaked_volumes={leaked_v}",
            )
        )
    routes_readable = (
        before_fw["ip_route"]["rc"] == 0 and after_fw["ip_route"]["rc"] == 0
    )
    checks.append(
        CheckResult(
            "host_safety:host_routes_identical_after_teardown",
            _status(after_fw["ip_route"] == before_fw["ip_route"])
            if routes_readable
            else "SKIPPED",
            f"before={before_fw['ip_route']} after={after_fw['ip_route']}",
        )
    )
    nft_after_readable = (
        before_fw["nft_tables"]["rc"] == 0 and after_fw["nft_tables"]["rc"] == 0
    )
    checks.append(
        CheckResult(
            "host_safety:host_nft_identical_after_teardown",
            _status(after_fw["nft_tables"] == before_fw["nft_tables"])
            if nft_after_readable
            else "SKIPPED",
            f"before={before_fw['nft_tables']} after={after_fw['nft_tables']}"
            if nft_after_readable
            else (
                f"host nft unreadable (non-root): {before_fw['nft_tables']['stderr']!r}"
            ),
        )
    )

    failed = [c for c in checks if c.status == "FAIL"]
    skipped = [c for c in checks if c.status == "SKIPPED"]
    passed = [c for c in checks if c.status == "PASS"]
    print(f"=== Team Docker Isolation Check (backend={args.backend}) ===")
    for c in checks:
        print(f"[{c.status}] {c.name}: {c.detail}")
    print(
        f"Summary: {len(passed)} passed, {len(skipped)} skipped, {len(failed)} failed"
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
