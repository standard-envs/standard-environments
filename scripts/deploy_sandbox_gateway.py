"""Deploy a new sandbox gateway VM, verify identity and cut over private DNS."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
IDENTITY_PROBE_USER_AGENT = "se-sandbox-gateway-deploy/1.0"
INSTANCE_PREFIX = "se-gateway-"
PROBE_SANDBOX_ID = "00000000-0000-0000-0000-000000000000"
RETRY_BACKOFF_SECONDS = (5, 10, 20, 30)

Runner = Callable[..., subprocess.CompletedProcess[str]]


class DeployError(RuntimeError):
    """Raised when a deploy step fails before or after cutover."""


def _default_run(
    args: list[str],
    *,
    input_text: str | None = None,
    check: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one subprocess command capturing text output with optional deadline."""
    try:
        return subprocess.run(
            args,
            input=input_text,
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if check:
            raise
        return subprocess.CompletedProcess(
            args, returncode=124, stdout="", stderr="timed out"
        )


def _validate_image(image: str, repository: str) -> str:
    """Require an immutable digest in the gateway's own repository."""
    expected_prefix = f"{repository.rstrip('/')}/sandbox-gateway@"
    if not image.startswith(expected_prefix):
        raise DeployError(f"image {image!r} is not under {expected_prefix}")
    digest = image.removeprefix(expected_prefix)
    if not DIGEST_RE.fullmatch(digest):
        raise DeployError(f"image {image!r} does not carry a sha256 digest")
    return digest


def _instance_name(zone: str, digest: str, now: datetime | None = None) -> str:
    """Build a GCE-valid se-gateway- instance name unique to this rollout."""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d%H%M%S")
    short_digest = digest.removeprefix("sha256:")[:8]
    name = f"{INSTANCE_PREFIX}{zone}-{short_digest}-{stamp}"
    if not name.startswith(INSTANCE_PREFIX) or name.startswith("se-sbx-"):
        raise DeployError(f"refusing unsafe instance name {name!r}")
    return name[:63].rstrip("-")


def _ssh_args(
    project: str, zone: str, instance: str, command: str, deployer_account: str
) -> list[str]:
    """Build a non-interactive IAP SSH gcloud command."""
    return [
        "gcloud",
        "compute",
        "ssh",
        instance,
        f"--project={project}",
        f"--zone={zone}",
        f"--account={deployer_account}",
        "--tunnel-through-iap",
        "--quiet",
        "--ssh-flag=-oBatchMode=yes",
        f"--command={command}",
    ]


def _identity_probe_script(audience: str) -> str:
    """Return remote Python verifying the VM's ID token via access-changes."""
    # This route is served by a router added to the deployed API; the workflow runs
    # only where SANDBOX_GATEWAY_PROJECT is set, which is only such a deployment.
    url = f"{audience.rstrip('/')}/api/internal/sandbox-gateway/access-changes"
    meta_url = (
        "http://metadata.google.internal/computeMetadata/v1/instance/"
        "service-accounts/default/identity"
    )
    return "\n".join(
        [
            "import json, sys, urllib.error, urllib.parse, urllib.request",
            f"aud = {audience.rstrip('/')!r}",
            f"url = {url!r}",
            f"meta = {meta_url!r} + '?audience='"
            " + urllib.parse.quote(aud, safe='') + '&format=full'",
            "req = urllib.request.Request(meta, headers={'Metadata-Flavor': 'Google'})",
            "with urllib.request.urlopen(req, timeout=15) as resp:",
            "    token = resp.read().decode('utf-8').strip()",
            "if not token:",
            "    print('empty_token'); sys.exit(1)",
            "call = urllib.request.Request(",
            "    url, data=b'[]', method='POST',",
            "    headers={",
            "        'Authorization': 'Bearer ' + token,",
            "        'Content-Type': 'application/json',",
            f"        'User-Agent': {IDENTITY_PROBE_USER_AGENT!r},",
            "    },",
            ")",
            "try:",
            "    with urllib.request.urlopen(call, timeout=30) as resp:",
            "        body = resp.read().decode('utf-8')",
            "        code = resp.status",
            "except urllib.error.HTTPError as exc:",
            "    print(f'status={exc.code}'); sys.exit(1)",
            "if code != 200:",
            "    print(f'status={code}'); sys.exit(1)",
            "if json.loads(body) != []:",
            "    print('unexpected_body'); sys.exit(1)",
            "print('ok')",
        ]
    )


def _resolve_template(
    run: Runner, project: str, template: str, template_digest: str = ""
) -> str:
    """Use the override, match the digest or default to the newest gateway template."""
    if template:
        return template
    done = run(
        [
            "gcloud",
            "compute",
            "instance-templates",
            "list",
            f"--project={project}",
            f"--filter=name~^{INSTANCE_PREFIX}",
            "--sort-by=~creationTimestamp",
            *([] if template_digest else ["--limit=1"]),
            "--format=value(name)",
        ]
    )
    for name in done.stdout.splitlines():
        if name and (
            not template_digest
            or hashlib.sha256(name.encode()).hexdigest() == template_digest
        ):
            return name
    raise DeployError(f"no {INSTANCE_PREFIX}* instance template found in {project}")


def _read_template_metadata(run: Runner, project: str, template: str) -> dict[str, str]:
    """Read template metadata key/value entries so instance creation preserves them."""
    done = run(
        [
            "gcloud",
            "compute",
            "instance-templates",
            "describe",
            template,
            f"--project={project}",
            "--format=json",
        ]
    )
    doc = json.loads(done.stdout)
    items = (doc.get("properties") or {}).get("metadata", {}).get("items") or []
    return {
        str(item["key"]): str(item.get("value", ""))
        for item in items
        if isinstance(item, dict) and "key" in item
    }


def _create_instance(
    run: Runner,
    project: str,
    zone: str,
    template: str,
    name: str,
    image: str,
) -> None:
    """Create the replacement VM with template metadata plus se-gateway-image."""
    metadata = _read_template_metadata(run, project, template)
    metadata["se-gateway-image"] = image
    cache_root = Path.home() / ".cache" / "ge-ops"
    cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="se-gateway-meta-", dir=cache_root) as tmp:
        entries: list[str] = []
        for idx, (key, value) in enumerate(sorted(metadata.items())):
            path = Path(tmp) / f"meta-{idx}"
            path.write_text(value, encoding="utf-8")
            entries.append(f"{key}={path}")
        delimiter = ","
        if any("," in entry for entry in entries) or entries[0].startswith("^"):
            for candidate in ("@", "|", ":", ";", "~"):
                if not any(candidate in entry for entry in entries):
                    delimiter = candidate
                    break
            else:
                raise DeployError("metadata keys/paths leave no safe gcloud delimiter")
        meta_value = (
            ",".join(entries)
            if delimiter == ","
            else f"^{delimiter}^{delimiter.join(entries)}"
        )
        run(
            [
                "gcloud",
                "compute",
                "instances",
                "create",
                name,
                f"--project={project}",
                f"--zone={zone}",
                f"--source-instance-template={template}",
                f"--metadata-from-file={meta_value}",
            ]
        )


def _grant_os_login(
    run: Runner, project: str, zone: str, name: str, deployer_account: str
) -> None:
    """Grant the deployer SSH and sudo on this gateway for probes and later drain."""
    run(
        [
            "gcloud",
            "compute",
            "instances",
            "add-iam-policy-binding",
            name,
            f"--project={project}",
            f"--zone={zone}",
            f"--member=serviceAccount:{deployer_account}",
            "--role=roles/compute.osAdminLogin",
            "--condition=None",
            "--quiet",
        ]
    )


def _add_to_group(run: Runner, project: str, zone: str, group: str, name: str) -> None:
    """Register the replacement VM in the zone's unmanaged instance group."""
    run(
        [
            "gcloud",
            "compute",
            "instance-groups",
            "unmanaged",
            "add-instances",
            group,
            f"--project={project}",
            f"--zone={zone}",
            f"--instances={name}",
        ]
    )


def _remove_from_group(
    run: Runner, project: str, zone: str, group: str, name: str
) -> None:
    """Best-effort removal of a VM from the zone's unmanaged instance group."""
    run(
        [
            "gcloud",
            "compute",
            "instance-groups",
            "unmanaged",
            "remove-instances",
            group,
            f"--project={project}",
            f"--zone={zone}",
            f"--instances={name}",
            "--quiet",
        ],
        check=False,
    )


def _delete_instance(
    run: Runner, project: str, zone: str, name: str, *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Delete one gateway instance in *zone*."""
    return run(
        [
            "gcloud",
            "compute",
            "instances",
            "delete",
            name,
            f"--project={project}",
            f"--zone={zone}",
            "--quiet",
        ],
        check=check,
    )


def _internal_ip(run: Runner, project: str, zone: str, name: str) -> str:
    """Read the new instance's primary VPC internal IPv4 address."""
    done = run(
        [
            "gcloud",
            "compute",
            "instances",
            "describe",
            name,
            f"--project={project}",
            f"--zone={zone}",
            "--format=json",
        ]
    )
    doc = json.loads(done.stdout)
    interfaces = doc.get("networkInterfaces") or []
    ip = interfaces[0].get("networkIP", "") if interfaces else ""
    if not ip:
        raise DeployError(f"instance {name} has no internal VPC IP")
    return str(ip)


def _retry_ssh(
    run: Runner,
    project: str,
    zone: str,
    name: str,
    deployer_account: str,
    cmd: str,
    label: str,
    deadline: float,
    timeout_seconds: int,
    *,
    is_ok: Callable[[subprocess.CompletedProcess[str]], bool],
    monotonic: Callable[[], float],
    sleeper: Callable[[float], None],
) -> None:
    """Retry one SSH check with failure-only backoff until *deadline*."""
    attempt = 0
    last_detail = ""
    # polling-allowed: failure-only backoff while a new gateway VM boots or registers
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            suffix = f": {last_detail}" if last_detail else ""
            raise DeployError(f"{label} timed out after {timeout_seconds}s{suffix}")
        result = run(
            _ssh_args(project, zone, name, cmd, deployer_account),
            check=False,
            timeout=min(90.0, remaining),
        )
        if is_ok(result):
            return
        last_detail = (
            result.stdout.strip()
            or result.stderr.strip()
            or f"exit {result.returncode}"
        )
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise DeployError(
                f"{label} timed out after {timeout_seconds}s: {last_detail}"
            )
        delay = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
        attempt += 1
        sleeper(min(delay, remaining))


def _wait_healthz(
    run: Runner,
    project: str,
    zone: str,
    name: str,
    deployer_account: str,
    outside_port: int,
    deadline: float,
    timeout_seconds: int,
    *,
    monotonic: Callable[[], float],
    sleeper: Callable[[float], None],
) -> None:
    """Wait until /healthz on the VM itself returns HTTP 200 before joining."""
    cmd = (
        f"curl -sS -o /dev/null -w '%{{http_code}}' --max-time 10 "
        f"http://127.0.0.1:{outside_port}/healthz"
    )
    _retry_ssh(
        run,
        project,
        zone,
        name,
        deployer_account,
        cmd,
        "healthz",
        deadline,
        timeout_seconds,
        is_ok=lambda res: res.returncode == 0 and res.stdout.strip() == "200",
        monotonic=monotonic,
        sleeper=sleeper,
    )


def _wait_proxy_ready(
    run: Runner,
    project: str,
    zone: str,
    name: str,
    deployer_account: str,
    proxy_port: int,
    deadline: float,
    timeout_seconds: int,
    *,
    monotonic: Callable[[], float],
    sleeper: Callable[[float], None],
) -> None:
    """Require an authentication challenge from the local proxy before joining."""
    cmd = (
        f"curl -sS -o /dev/null -w '%{{http_code}}' --max-time 10 "
        f"--noproxy '' --proxy http://127.0.0.1:{proxy_port} "
        f"--proxy-user {PROBE_SANDBOX_ID}:invalid-probe http://example.com/"
    )
    _retry_ssh(
        run,
        project,
        zone,
        name,
        deployer_account,
        cmd,
        "proxy readiness",
        deadline,
        timeout_seconds,
        is_ok=lambda res: res.returncode == 0 and res.stdout.strip() == "407",
        monotonic=monotonic,
        sleeper=sleeper,
    )


def _wait_healthy(
    run: Runner,
    project: str,
    zone: str,
    name: str,
    deployer_account: str,
    admin_port: int,
    deadline: float,
    timeout_seconds: int,
    *,
    monotonic: Callable[[], float],
    sleeper: Callable[[float], None],
) -> None:
    """Wait until /admin/wait-healthy confirms the load balancer's probes pass."""
    cmd = f"curl -fsS --max-time 60 http://127.0.0.1:{admin_port}/admin/wait-healthy"
    _retry_ssh(
        run,
        project,
        zone,
        name,
        deployer_account,
        cmd,
        "wait-healthy",
        deadline,
        timeout_seconds,
        is_ok=lambda res: res.returncode == 0,
        monotonic=monotonic,
        sleeper=sleeper,
    )


def _verify_probes(
    run: Runner,
    project: str,
    zone: str,
    name: str,
    deployer_account: str,
    audience: str,
    inside_port: int,
) -> None:
    """Confirm gateway identity passes and the inside port rejects invalid tokens."""
    identity = run(
        _ssh_args(project, zone, name, "python3 -", deployer_account),
        input_text=_identity_probe_script(audience),
        check=False,
    )
    if identity.returncode != 0 or identity.stdout.strip() != "ok":
        detail = identity.stdout.strip() or identity.stderr.strip() or "failed"
        raise DeployError(f"gateway identity check failed: {detail}")
    boot_cmd = (
        f"curl -sS -o /dev/null -w '%{{http_code}}' --max-time 15 -X POST "
        f"-H {shlex.quote('X-SE-Sandbox-Id: ' + PROBE_SANDBOX_ID)} "
        f"-H {shlex.quote('X-SE-Sandbox-Token: invalid-probe')} "
        f"http://127.0.0.1:{inside_port}/v1/boot"
    )
    boot = run(_ssh_args(project, zone, name, boot_cmd, deployer_account), check=False)
    if boot.returncode != 0 or boot.stdout.strip() != "401":
        detail = boot.stdout.strip() or boot.stderr.strip() or f"exit {boot.returncode}"
        raise DeployError(f"inside /v1/boot probe returned {detail!r} (expected 401)")


def _cleanup_instance(
    run: Runner,
    project: str,
    zone: str,
    group: str,
    name: str,
    *,
    joined_group: bool,
) -> None:
    """Remove *name* from *group* when joined and delete only *name*."""
    if joined_group:
        _remove_from_group(run, project, zone, group, name)
    cleaned = _delete_instance(run, project, zone, name, check=False)
    if cleaned.returncode != 0:
        print(
            f"warning: cleanup delete of {name} failed: "
            f"{cleaned.stderr.strip() or f'exit {cleaned.returncode}'}",
            file=sys.stderr,
        )


def _read_dns_rrdatas(
    run: Runner,
    project: str,
    dns_zone: str,
    dns_name: str,
) -> list[str]:
    """Read the current A-record rrdatas list for *dns_name*."""
    described = run(
        [
            "gcloud",
            "dns",
            "record-sets",
            "describe",
            dns_name,
            f"--project={project}",
            f"--zone={dns_zone}",
            "--type=A",
            "--format=json",
        ]
    )
    rrdatas = json.loads(described.stdout).get("rrdatas") or []
    return [str(entry) for entry in rrdatas]


def _update_and_confirm_dns(
    run: Runner,
    project: str,
    dns_zone: str,
    dns_name: str,
    internal_ip: str,
) -> None:
    """Point the private A record at *internal_ip* and read it back to confirm."""
    run(
        [
            "gcloud",
            "dns",
            "record-sets",
            "update",
            dns_name,
            f"--project={project}",
            f"--zone={dns_zone}",
            "--type=A",
            "--ttl=30",
            f"--rrdatas={internal_ip}",
        ]
    )
    rrdatas = _read_dns_rrdatas(run, project, dns_zone, dns_name)
    if rrdatas != [internal_ip]:
        raise DeployError(
            f"private DNS {dns_name} resolved to {rrdatas!r}, "
            f"expected {[internal_ip]!r}"
        )


def _cut_over_dns(
    run: Runner,
    project: str,
    zone: str,
    group: str,
    name: str,
    dns_zone: str,
    dns_name: str,
    internal_ip: str,
) -> None:
    """Update DNS; on failure, re-read the record to decide whether *name* stays."""
    try:
        _update_and_confirm_dns(run, project, dns_zone, dns_name, internal_ip)
        return
    except (subprocess.CalledProcessError, DeployError, ValueError) as exc:
        original_error = exc
    try:
        current = _read_dns_rrdatas(run, project, dns_zone, dns_name)
    except (subprocess.CalledProcessError, ValueError) as read_exc:
        raise DeployError(
            f"DNS update failed ({original_error}) and re-read failed ({read_exc}); "
            f"leaving VM {name} untouched; inspect VM {name} and record {dns_name}"
        ) from read_exc
    if current == [internal_ip]:
        print(
            f"warning: DNS check hit {original_error}, but {dns_name} holds "
            f"{internal_ip}; continuing cutover",
            file=sys.stderr,
        )
        return
    _cleanup_instance(run, project, zone, group, name, joined_group=True)
    raise DeployError(
        f"private DNS {dns_name} resolved to {current!r}, expected {[internal_ip]!r} "
        f"after {original_error}; removed new VM {name}"
    ) from original_error


def _retire_older_instances(
    run: Runner,
    project: str,
    zone: str,
    group: str,
    new_name: str,
    deployer_account: str,
) -> None:
    """Signal older running gateways with SIGUSR1 and remove powered-off ones."""
    listed = run(
        [
            "gcloud",
            "compute",
            "instances",
            "list",
            f"--project={project}",
            f"--zones={zone}",
            f"--filter=name~^{INSTANCE_PREFIX}",
            "--format=json",
        ],
        check=False,
    )
    if listed.returncode != 0:
        print(
            f"warning: could not list older gateways: "
            f"{listed.stderr.strip() or f'exit {listed.returncode}'}",
            file=sys.stderr,
        )
        return
    try:
        rows: list[dict[str, Any]] = json.loads(listed.stdout)
    except ValueError as exc:
        print(f"warning: could not parse older gateway list: {exc}", file=sys.stderr)
        return
    for row in rows:
        name = str(row.get("name", ""))
        status = str(row.get("status", ""))
        if not name or name == new_name:
            continue
        if status == "RUNNING":
            # Cutover already moved DNS; retirement errors warn so the digest records.
            killed = run(
                _ssh_args(
                    project,
                    zone,
                    name,
                    "sudo -n docker kill --signal=USR1 sandbox-gateway",
                    deployer_account,
                ),
                check=False,
            )
            if killed.returncode != 0:
                print(
                    f"warning: could not signal {name}: "
                    f"{killed.stderr.strip() or f'exit {killed.returncode}'}",
                    file=sys.stderr,
                )
        elif status == "TERMINATED":
            # Review finding declined: intended and in the runbook. A drained VM is
            # powered off, holds only its small disk, and the next rollout deletes it.
            _remove_from_group(run, project, zone, group, name)
            removed = _delete_instance(run, project, zone, name, check=False)
            if removed.returncode != 0:
                print(
                    f"warning: could not delete {name}: "
                    f"{removed.stderr.strip() or f'exit {removed.returncode}'}",
                    file=sys.stderr,
                )


def deploy(
    *,
    project: str,
    deployer_account: str,
    zone: str,
    group: str,
    dns_zone: str,
    dns_name: str,
    image: str,
    repository: str,
    audience: str,
    template: str = "",
    template_digest: str = "",
    inside_port: int = 8443,
    outside_port: int = 8080,
    admin_port: int = 8081,
    proxy_port: int = 8444,
    wait_timeout_seconds: int = 600,
    last_digest: str = "",
    run: Runner = _default_run,
    monotonic: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> str | None:
    """Roll out *image* in *zone*; return the created VM name, or None if skipped."""
    digest = _validate_image(image, repository)
    if last_digest and last_digest == image:
        print(f"sandbox-gateway unchanged at {image}; skipping deploy")
        return None
    chosen_template = _resolve_template(run, project, template, template_digest)
    name = _instance_name(zone, digest, now=now)
    deadline = monotonic() + wait_timeout_seconds
    attempted_create = False
    joined_group = False
    try:
        attempted_create = True
        _create_instance(run, project, zone, chosen_template, name, image)
        _grant_os_login(run, project, zone, name, deployer_account)
        ip = _internal_ip(run, project, zone, name)
        _wait_healthz(
            run,
            project,
            zone,
            name,
            deployer_account,
            outside_port,
            deadline,
            wait_timeout_seconds,
            monotonic=monotonic,
            sleeper=sleeper,
        )
        _wait_proxy_ready(
            run,
            project,
            zone,
            name,
            deployer_account,
            proxy_port,
            deadline,
            wait_timeout_seconds,
            monotonic=monotonic,
            sleeper=sleeper,
        )
        _verify_probes(
            run, project, zone, name, deployer_account, audience, inside_port
        )
        # Join only after identity and boot probes pass; wait-healthy checks LB probes.
        joined_group = True
        _add_to_group(run, project, zone, group, name)
        _wait_healthy(
            run,
            project,
            zone,
            name,
            deployer_account,
            admin_port,
            deadline,
            wait_timeout_seconds,
            monotonic=monotonic,
            sleeper=sleeper,
        )
    except BaseException:
        if attempted_create:
            _cleanup_instance(
                run, project, zone, group, name, joined_group=joined_group
            )
        raise
    _cut_over_dns(run, project, zone, group, name, dns_zone, dns_name, ip)
    _retire_older_instances(run, project, zone, group, name, deployer_account)
    return name


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and execute one sandbox gateway rollout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--deployer-account", required=True)
    parser.add_argument("--zone", required=True)
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument("--template", default="")
    selector.add_argument("--template-digest", default="")
    parser.add_argument("--group", required=True)
    parser.add_argument("--dns-zone", required=True)
    parser.add_argument("--dns-name", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--audience", required=True)
    parser.add_argument("--inside-port", type=int, default=8443)
    parser.add_argument("--outside-port", type=int, default=8080)
    parser.add_argument("--proxy-port", type=int, default=8444)
    parser.add_argument("--admin-port", type=int, default=8081)
    parser.add_argument("--wait-timeout-seconds", type=int, default=600)
    parser.add_argument("--last-digest", default="")
    args = parser.parse_args(argv)
    try:
        name = deploy(
            project=args.project,
            deployer_account=args.deployer_account,
            zone=args.zone,
            template=args.template,
            template_digest=args.template_digest,
            group=args.group,
            dns_zone=args.dns_zone,
            dns_name=args.dns_name,
            image=args.image,
            repository=args.repository,
            audience=args.audience,
            inside_port=args.inside_port,
            outside_port=args.outside_port,
            admin_port=args.admin_port,
            proxy_port=args.proxy_port,
            wait_timeout_seconds=args.wait_timeout_seconds,
            last_digest=args.last_digest,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        msg = f"{exc}: {detail}" if detail else str(exc)
        print(f"sandbox-gateway deploy failed: {msg}", file=sys.stderr)
        return 1
    except (DeployError, ValueError) as exc:
        print(f"sandbox-gateway deploy failed: {exc}", file=sys.stderr)
        return 1
    if name:
        print(f"deployed {name} with {args.image}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
