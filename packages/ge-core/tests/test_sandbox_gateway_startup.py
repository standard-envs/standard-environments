"""Exercise the gateway boot script without installing software or starting services."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STARTUP = Path(__file__).resolve().parents[3] / "infra/sandboxes/gateway-startup.sh"


@pytest.fixture
def boot(tmp_path: Path) -> Path:
    """Render the startup files against fake metadata and host commands."""
    for directory in ("etc/systemd/system", "usr/local/bin", "run"):
        (tmp_path / directory).mkdir(parents=True)
    script = STARTUP.read_text()
    for prefix in ("/etc/", "/usr/local/bin/", "/run/"):
        script = script.replace(prefix, str(tmp_path) + prefix)
    stubs = """
docker() { :; }
gcloud() { :; }
nft() { :; }
systemctl() { echo "$@" >>systemctl.log; }
curl() {
  case "${!#}" in
    */se-gateway-proxy-control-port) echo 8082 ;;
    */se-gateway-proxy-port) echo 8444 ;;
    *) echo "${!#}" ;;
  esac
}
"""
    subprocess.run(["bash", "-c", stubs + script], cwd=tmp_path, check=True)
    return tmp_path


def test_split_gateway_units_and_environment(boot: Path) -> None:
    """Separate CA settings and require the firewall before starting the proxy."""
    files = boot / "etc/se-gateway"
    units = boot / "etc/systemd/system"
    core = (units / "sandbox-gateway.service").read_text()
    assert "--user 65532:65532" in core
    proxy = (units / "sandbox-gateway-proxy.service").read_text()
    firewall = (units / "se-gateway-proxy-firewall.service").read_text()
    assert "Before=docker.service sandbox-gateway-proxy.service" in firewall
    assert f"ExecStart=/usr/sbin/nft -f {files}/proxy-egress.nft" in firewall
    assert "Requires=docker.service se-gateway-proxy-firewall.service" in proxy
    assert re.search(r"^After=.*se-gateway-proxy-firewall.service", proxy, re.M)
    assert "--user 65533:65533" in proxy
    assert "--read-only" in proxy and "--tmpfs /tmp:rw,nosuid,nodev,noexec" in proxy
    assert "ExecStopPost=" in core and "ExecStopPost=" not in proxy
    assert "BindsTo=" not in proxy
    for unit, filename in ((core, "gateway.env"), (proxy, "proxy.env")):
        assert "--network host" in unit
        assert "--cap-drop=ALL" in unit
        assert "--security-opt=no-new-privileges:true" in unit
        assert f"--env-file {files}/{filename}" in unit
        assert (files / filename).stat().st_mode & 0o077 == 0
        assert f"--env-file {boot}/run/se-gateway-control.env" in unit
    core_env = (files / "gateway.env").read_text()
    assert "GE_SANDBOX_GATEWAY_ROLE=core" in core_env
    assert "GE_SANDBOX_GATEWAY_PROXY_CONTROL_PORT=8082" in core_env
    assert "GE_SANDBOX_PROXY_CA_SECRET=" in core_env
    assert "GE_SANDBOX_GATEWAY_AUDIENCE=" in core_env
    assert set((files / "proxy.env").read_text().splitlines()) == {
        "GE_SANDBOX_GATEWAY_ROLE=proxy",
        "GE_SANDBOX_GATEWAY_PROXY_HOST=0.0.0.0",
        "GE_SANDBOX_GATEWAY_PROXY_PORT=8444",
        "GE_SANDBOX_GATEWAY_PROXY_CONTROL_URL=http://127.0.0.1:8082",
    }
    enabled = (boot / "systemctl.log").read_text()
    assert enabled.startswith("mask nftables.service\n")
    for service in (
        "sandbox-gateway",
        "sandbox-gateway-proxy",
        "se-gateway-proxy-firewall",
    ):
        assert service + ".service" in enabled


@pytest.mark.parametrize("service", ["sandbox-gateway", "sandbox-gateway-proxy"])
def test_control_token_survives_restarts_within_one_boot(
    boot: Path, service: str
) -> None:
    """A new /run on reboot rotates the shared ephemeral credential."""
    unit = (boot / f"etc/systemd/system/{service}.service").read_text()
    helper = boot / "usr/local/bin/sandbox-gateway-control-env"
    assert f"ExecStartPre={helper}" in unit
    token = boot / "run/se-gateway-control.env"
    subprocess.run([helper], check=True)
    assert token.stat().st_mode & 0o077 == 0
    first = token.read_text()
    assert re.fullmatch(r"GE_SANDBOX_GATEWAY_PROXY_CONTROL_TOKEN=[0-9a-f]{64}\n", first)
    subprocess.run([helper], check=True)
    assert token.read_text() == first
    token.unlink()
    subprocess.run([helper], check=True)
    assert token.read_text() != first


def test_proxy_egress_exceptions_precede_local_and_private_rejections(
    boot: Path,
) -> None:
    """Pin both address families and the order of exceptions within the UID filter."""
    path = boot / "etc/se-gateway/proxy-egress.nft"
    assert path.exists()
    rules = path.read_text()
    assert "type filter hook output priority filter; policy accept;" in rules
    exceptions = [
        "ct state established ct direction reply ct original proto-dst 8444 "
        "tcp sport 8444 accept",
        "ip daddr 127.0.0.1 tcp dport 8082 accept",
        *(
            f"{family} daddr {ip} {proto} dport 53 accept"
            for family, ip in (("ip", "169.254.169.254"), ("ip6", "fd20:ce::254"))
            for proto in ("udp", "tcp")
        ),
    ]
    assert sorted(
        line.strip() for line in rules.splitlines() if line.endswith(" accept")
    ) == sorted(exceptions)
    for exception in exceptions:
        assert (
            rules.index("meta skuid != 65533 return")
            < rules.index(exception)
            < rules.index("reject")
        )
    for destination in (
        "ip daddr 169.254.0.0/16",
        "ip6 daddr { fd20:ce::254, fe80::/10 }",
        "ip daddr 127.0.0.0/8",
        "ip6 daddr ::1",
        "fib daddr type local",
        "ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10 }",
        "ip6 daddr fc00::/7",
    ):
        assert f"{destination} meta l4proto tcp reject with tcp reset" in rules
        assert f"{destination} reject with icmpx type admin-prohibited" in rules


@pytest.mark.skipif(
    os.geteuid() != 0 or not shutil.which("nft"), reason="requires root and nft"
)
def test_proxy_firewall_parses(boot: Path) -> None:
    """Check the rendered table with the kernel without applying it."""
    subprocess.run(
        ["nft", "--check", "-f", "-"],
        check=True,
        text=True,
        input=(boot / "etc/se-gateway/proxy-egress.nft").read_text(),
    )
