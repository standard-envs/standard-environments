"""Unit tests for scripts/deploy_sandbox_gateway.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "deploy_sandbox_gateway.py"
REPO = "us-east1-docker.pkg.dev/test-project/sandbox-gateway"
IMAGE = f"{REPO}/sandbox-gateway@sha256:" + "a" * 64
OTHER_IMAGE = f"{REPO}/sandbox-gateway@sha256:" + "b" * 64
AUDIENCE = "https://app.example.com"
DEPLOYER = "deployer@app-test.iam.gserviceaccount.com"


def _load():
    """Load scripts/deploy_sandbox_gateway.py without running its CLI."""
    spec = importlib.util.spec_from_file_location("deploy_sandbox_gateway", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _proc(
    args: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    """Build a synthetic CompletedProcess for the fake command runner."""
    return subprocess.CompletedProcess(
        args, returncode=returncode, stdout=stdout, stderr=stderr
    )


def _fake_runner(
    *,
    wait_codes: list[int] | None = None,
    health_code: str = "200",
    proxy_result: tuple[int, str] = (0, "407"),
    identity_rc: int = 0,
    identity_out: str = "ok\n",
    boot_code: str = "401",
    dns_readback: list[str] | None = None,
    existing_instances: list[dict[str, str]] | None = None,
    deny_grant: bool = False,
    templates: tuple[str, ...] = (),
):
    """Return a runner recording gcloud calls and stdin scripts."""
    calls: list[tuple[list[str], str | None]] = []
    waits = list(wait_codes if wait_codes is not None else [0])
    wait_idx = 0

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Dispatch fake gcloud responses in the order a rollout issues them."""
        nonlocal wait_idx
        calls.append((args, input_text))
        if deny_grant and "add-iam-policy-binding" in args:
            if check:
                raise subprocess.CalledProcessError(1, args, stderr="grant denied")
            return _proc(args, returncode=1, stderr="grant denied")
        if args[:3] == ["gcloud", "compute", "instance-templates"]:
            if args[3] == "list":
                listed = templates[:1] if "--limit=1" in args else templates
                return _proc(args, stdout="\n".join(listed))
            return _proc(
                args,
                stdout=json.dumps(
                    {
                        "properties": {
                            "metadata": {
                                "items": [
                                    {"key": "se-gateway-audience", "value": AUDIENCE}
                                ]
                            }
                        }
                    }
                ),
            )
        if args[:3] == ["gcloud", "compute", "instances"] and args[3] == "describe":
            return _proc(
                args,
                stdout=json.dumps(
                    {"networkInterfaces": [{"networkIP": "10.125.16.42"}]}
                ),
            )
        if args[:3] == ["gcloud", "compute", "instances"] and args[3] == "list":
            rows = existing_instances or []
            return _proc(args, stdout=json.dumps(rows))
        if args[:3] == ["gcloud", "compute", "ssh"]:
            cmd = next(
                a.removeprefix("--command=") for a in args if a.startswith("--command=")
            )
            if "/admin/wait-healthy" in cmd:
                rc = waits[min(wait_idx, len(waits) - 1)]
                wait_idx += 1
                return _proc(args, returncode=rc)
            if "/healthz" in cmd:
                return _proc(args, stdout=health_code)
            if "--proxy-user" in cmd:
                return _proc(args, *proxy_result)
            if cmd == "python3 -":
                return _proc(args, returncode=identity_rc, stdout=identity_out)
            if "/v1/boot" in cmd:
                return _proc(args, stdout=boot_code)
            return _proc(args)
        if args[:3] == ["gcloud", "dns", "record-sets"] and args[3] == "describe":
            rrdatas = ["10.125.16.42"] if dns_readback is None else dns_readback
            return _proc(args, stdout=json.dumps({"rrdatas": rrdatas}))
        return _proc(args)

    return run, calls


def _deploy_kwargs(run: Any, **overrides: Any) -> dict[str, Any]:
    """Return baseline arguments for deploy()."""
    base: dict[str, Any] = {
        "project": "sandboxes-test",
        "deployer_account": DEPLOYER,
        "zone": "us-east1-b",
        "template": "se-gateway-tpl-1",
        "group": "se-gateway-us-east1-b",
        "dns_zone": "se-sandboxes-internal",
        "dns_name": "gateway.se-sandboxes.internal.",
        "image": IMAGE,
        "repository": REPO,
        "audience": AUDIENCE,
        "run": run,
        "monotonic": iter([0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 1000.0]).__next__,
        "sleeper": lambda _: None,
        "now": datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC),
    }
    base.update(overrides)
    return base


def test_unchanged_digest_skips_deploy_without_gcloud_calls() -> None:
    """An unchanged digest makes no cloud call."""
    mod = _load()
    run, calls = _fake_runner()

    result = mod.deploy(**_deploy_kwargs(run, last_digest=IMAGE))

    assert result is None
    assert calls == []


def test_deploy_verifies_health_identity_boot_and_dns_before_signalling_old() -> None:
    """Signal older gateways only after health, identity, boot and DNS readback."""
    mod = _load()
    existing = [
        {"name": "se-gateway-us-east1-b-old1", "status": "RUNNING"},
        {"name": "se-gateway-us-east1-b-dead", "status": "TERMINATED"},
    ]
    run, calls = _fake_runner(existing_instances=existing, wait_codes=[1, 0])

    new_name = mod.deploy(**_deploy_kwargs(run))

    assert new_name is not None
    assert new_name.startswith("se-gateway-us-east1-b-")
    assert not new_name.startswith("se-sbx-")
    summary = [" ".join(args[:4]) for args, _ in calls]
    dns_update_idx = next(
        i
        for i, (a, _) in enumerate(calls)
        if a[:4] == ["gcloud", "dns", "record-sets", "update"]
    )
    dns_desc_idx = next(
        i
        for i, (a, _) in enumerate(calls)
        if a[:4] == ["gcloud", "dns", "record-sets", "describe"]
    )
    create_idx = next(
        i
        for i, (a, _) in enumerate(calls)
        if a[:4] == ["gcloud", "compute", "instances", "create"]
    )
    add_idx = next(
        i
        for i, (a, _) in enumerate(calls)
        if a[:5]
        == ["gcloud", "compute", "instance-groups", "unmanaged", "add-instances"]
    )
    wait_idx = next(
        i
        for i, (a, _) in enumerate(calls)
        if any("/admin/wait-healthy" in x for x in a)
    )
    health_idx = next(
        i for i, (a, _) in enumerate(calls) if any("/healthz" in x for x in a)
    )
    assert any(
        "--proxy http://127.0.0.1:8444" in arg
        and "--proxy-user 00000000-0000-0000-0000-000000000000:invalid-probe" in arg
        and "--noproxy ''" in arg
        for args, _ in calls[health_idx + 1 : add_idx]
        for arg in args
    )
    grants = [a for a, _ in calls if "add-iam-policy-binding" in a]
    assert grants == [
        [
            "gcloud",
            "compute",
            "instances",
            "add-iam-policy-binding",
            new_name,
            "--project=sandboxes-test",
            "--zone=us-east1-b",
            f"--member=serviceAccount:{DEPLOYER}",
            "--role=roles/compute.osAdminLogin",
            "--condition=None",
            "--quiet",
        ]
    ]
    assert create_idx < calls.index((grants[0], None)) < health_idx
    id_idx = next(
        i
        for i, (a, _) in enumerate(calls)
        if any(x == "--command=python3 -" for x in a)
    )
    boot_idx = next(
        i for i, (a, _) in enumerate(calls) if any("/v1/boot" in x for x in a)
    )
    usr1_idx = next(i for i, (a, _) in enumerate(calls) if any("USR1" in x for x in a))
    del_idx = next(
        i
        for i, (a, _) in enumerate(calls)
        if a[:4] == ["gcloud", "compute", "instances", "delete"]
    )
    assert (
        create_idx
        < health_idx
        < id_idx
        < boot_idx
        < add_idx
        < wait_idx
        < dns_update_idx
        < dns_desc_idx
        < usr1_idx
    )
    assert "se-gateway-us-east1-b-old1" in calls[usr1_idx][0]
    assert (
        "--command=sudo -n docker kill --signal=USR1 sandbox-gateway"
        in calls[usr1_idx][0]
    )
    assert "se-gateway-us-east1-b-dead" in calls[del_idx][0]
    assert "gcloud compute instances create" in summary
    # Token is never put on command lines or printed by the probe script.
    script = calls[id_idx][1]
    assert script is not None
    assert "access-changes" in script
    assert "print(token" not in script
    assert "Bearer" in script
    assert not any("Bearer" in arg for arg in calls[id_idx][0])


def test_denied_login_grant_deletes_the_replacement_before_ssh() -> None:
    """An instance IAM error rolls back the new VM before any SSH or cutover."""
    mod = _load()
    run, calls = _fake_runner(deny_grant=True)

    with pytest.raises(subprocess.CalledProcessError) as error:
        mod.deploy(**_deploy_kwargs(run))

    created = next(a[4] for a, _ in calls if a[3] == "create")
    assert error.value.cmd[3:5] == ["add-iam-policy-binding", created]
    assert [a[:5] for a, _ in calls if a[3] == "delete"] == [
        ["gcloud", "compute", "instances", "delete", created]
    ]
    assert not any(a[2] in ("ssh", "instance-groups", "record-sets") for a, _ in calls)


@pytest.mark.parametrize(
    ("label", "runner_kwargs", "expect_joined"),
    [
        ("draining-healthz", {"health_code": "503"}, False),
        ("identity-401", {"identity_rc": 1, "identity_out": "status=401\n"}, False),
        ("identity-403", {"identity_rc": 1, "identity_out": "status=403\n"}, False),
        ("proxy-503", {"proxy_result": (0, "503")}, False),
        ("proxy-refused", {"proxy_result": (7, "000")}, False),
        ("proxy-failed", {"proxy_result": (1, "407")}, False),
        ("boot-503", {"boot_code": "503"}, False),
        ("wait-timeout", {"wait_codes": [1, 1, 1]}, True),
    ],
)
def test_failed_check_removes_only_new_instance_and_keeps_dns_and_old(
    label: str, runner_kwargs: dict[str, Any], expect_joined: bool
) -> None:
    """Any failed pre-cutover check deletes only the replacement VM."""
    mod = _load()
    existing = [{"name": "se-gateway-us-east1-b-old1", "status": "RUNNING"}]
    run, calls = _fake_runner(existing_instances=existing, **runner_kwargs)
    ticks = iter([0.0, 1.0, 2.0, 3.0, 4.0, 601.0, 602.0])

    with pytest.raises(mod.DeployError):
        mod.deploy(
            **_deploy_kwargs(
                run,
                wait_timeout_seconds=600,
                monotonic=ticks.__next__,
            )
        )

    assert not any(a[:3] == ["gcloud", "dns", "record-sets"] for a, _ in calls), label
    assert not any("USR1" in x for a, _ in calls for x in a), label
    joined = any(
        a[:5] == ["gcloud", "compute", "instance-groups", "unmanaged", "add-instances"]
        for a, _ in calls
    )
    removed = any(
        a[:5]
        == ["gcloud", "compute", "instance-groups", "unmanaged", "remove-instances"]
        for a, _ in calls
    )
    assert joined is expect_joined, label
    assert removed is expect_joined, label
    deletes = [
        a for a, _ in calls if a[:4] == ["gcloud", "compute", "instances", "delete"]
    ]
    assert len(deletes) == 1, label
    assert deletes[0][4].startswith("se-gateway-us-east1-b-aaaaaaaa-"), label
    assert "se-gateway-us-east1-b-old1" not in deletes[0], label


def test_dns_readback_mismatch_cleans_up_new_instance_and_keeps_old() -> None:
    """When DNS still points elsewhere after re-read, remove and delete the new VM."""
    mod = _load()
    existing = [{"name": "se-gateway-us-east1-b-old1", "status": "RUNNING"}]
    run, calls = _fake_runner(
        existing_instances=existing, dns_readback=["10.125.16.99"]
    )

    with pytest.raises(mod.DeployError, match="resolved to"):
        mod.deploy(**_deploy_kwargs(run))

    assert any(
        a[:5]
        == ["gcloud", "compute", "instance-groups", "unmanaged", "remove-instances"]
        for a, _ in calls
    )
    deletes = [
        a for a, _ in calls if a[:4] == ["gcloud", "compute", "instances", "delete"]
    ]
    assert len(deletes) == 1
    assert deletes[0][4].startswith("se-gateway-us-east1-b-aaaaaaaa-")
    assert not any("USR1" in x for a, _ in calls for x in a)


def test_dns_update_error_when_reread_shows_new_ip_retires_old() -> None:
    """If DNS already holds the new IP on re-read, keep the new VM and retire old."""
    mod = _load()
    existing = [{"name": "se-gateway-us-east1-b-old1", "status": "RUNNING"}]
    base_run, calls = _fake_runner(
        existing_instances=existing, dns_readback=["10.125.16.42"]
    )

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Fail dns update while subsequent describe shows the new IP landed."""
        if args[:4] == ["gcloud", "dns", "record-sets", "update"]:
            calls.append((args, input_text))
            raise subprocess.CalledProcessError(1, args, stderr="transient timeout")
        return base_run(args, input_text=input_text, check=check, timeout=timeout)

    name = mod.deploy(**_deploy_kwargs(run))

    assert name is not None
    assert not any(
        a[:4] == ["gcloud", "compute", "instances", "delete"] for a, _ in calls
    )
    assert any("USR1" in x for a, _ in calls for x in a)


def test_dns_error_when_reread_fails_deletes_nothing_and_names_vm_and_record() -> None:
    """When DNS cannot be re-read after failure, keep the VM and name both."""
    mod = _load()
    existing = [{"name": "se-gateway-us-east1-b-old1", "status": "RUNNING"}]
    base_run, calls = _fake_runner(existing_instances=existing)

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Fail both dns update and describe."""
        if args[:3] == ["gcloud", "dns", "record-sets"]:
            calls.append((args, input_text))
            raise subprocess.CalledProcessError(1, args, stderr="dns unavailable")
        return base_run(args, input_text=input_text, check=check, timeout=timeout)

    with pytest.raises(mod.DeployError) as exc_info:
        mod.deploy(**_deploy_kwargs(run))

    msg = str(exc_info.value)
    assert "se-gateway-us-east1-b-aaaaaaaa-" in msg
    assert "gateway.se-sandboxes.internal." in msg
    assert not any(
        a[:5]
        == ["gcloud", "compute", "instance-groups", "unmanaged", "remove-instances"]
        for a, _ in calls
    )
    assert not any(
        a[:4] == ["gcloud", "compute", "instances", "delete"] for a, _ in calls
    )
    assert not any("USR1" in x for a, _ in calls for x in a)


def test_rejects_unpinned_or_wrong_repository_image() -> None:
    """Only a sha256 digest in the gateway's repository is accepted."""
    mod = _load()
    run, calls = _fake_runner()

    with pytest.raises(mod.DeployError):
        mod.deploy(**_deploy_kwargs(run, image=f"{REPO}/sandbox-gateway:latest"))
    with pytest.raises(mod.DeployError):
        mod.deploy(
            **_deploy_kwargs(
                run,
                image="us-east1-docker.pkg.dev/other/ge/sandbox-gateway@sha256:"
                + "a" * 64,
            )
        )
    assert calls == []


@pytest.mark.parametrize("pinned", [True, False])
def test_gateway_template_selection(pinned: bool) -> None:
    """Describe and create from the selected template even after another apply."""
    mod = _load()
    older, newer = "se-gateway-tpl-1", "se-gateway-tpl-2"
    run, calls = _fake_runner(templates=(newer, older))
    digest = hashlib.sha256(older.encode()).hexdigest() if pinned else ""
    name = mod.deploy(**_deploy_kwargs(run, template="", template_digest=digest))
    assert name is not None
    listing, describe, create = (args for args, _ in calls[:3])
    assert listing[2:4] == ["instance-templates", "list"]
    assert "--filter=name~^se-gateway-" in listing
    assert ("--limit=1" in listing) == (not pinned)
    assert "--sort-by=~creationTimestamp" in listing
    expected = older if pinned else newer
    assert describe[2:5] == ["instance-templates", "describe", expected]
    assert create[2:4] == ["instances", "create"]
    assert f"--source-instance-template={expected}" in create


def test_missing_template_digest_does_not_create_a_vm() -> None:
    """A vanished template leaves the group and existing VMs untouched."""
    mod = _load()
    run, calls = _fake_runner(templates=("se-gateway-new",))
    with pytest.raises(
        mod.DeployError, match="no se-gateway-.* instance template found"
    ):
        mod.deploy(**_deploy_kwargs(run, template="", template_digest="a" * 64))
    assert [args[2:4] for args, _ in calls] == [["instance-templates", "list"]]


def test_cli_template_selectors_conflict(capsys: pytest.CaptureFixture[str]) -> None:
    """An override and a managed digest cannot both select the template."""
    mod = _load()
    with pytest.raises(SystemExit) as error:
        mod.main(["--template", "se-gateway-fixed", "--template-digest", "b" * 64])
    assert error.value.code == 2
    assert "not allowed with argument --template" in capsys.readouterr().err


def test_post_cutover_retire_failure_warns_without_failing_deploy(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failing SIGUSR1 on an older VM warns instead of failing the rollout."""
    mod = _load()
    existing = [{"name": "se-gateway-us-east1-b-old1", "status": "RUNNING"}]
    base_run, _ = _fake_runner(existing_instances=existing)

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Fail the SIGUSR1 docker kill call while keeping cutover healthy."""
        if args[:3] == ["gcloud", "compute", "ssh"] and any("USR1" in x for x in args):
            return _proc(args, returncode=1, stderr="No such container")
        return base_run(args, input_text=input_text, check=check, timeout=timeout)

    name = mod.deploy(**_deploy_kwargs(run))

    assert name is not None
    assert "could not signal se-gateway-us-east1-b-old1" in capsys.readouterr().err


def test_rollback_cleanup_failure_does_not_mask_original_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failing rollback delete logs a warning and re-raises the real DeployError."""
    mod = _load()
    base_run, _ = _fake_runner(health_code="503")

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Fail cleanup delete after the /healthz check already failed."""
        if args[:4] == ["gcloud", "compute", "instances", "delete"]:
            return _proc(args, returncode=1, stderr="transient 503")
        return base_run(args, input_text=input_text, check=check, timeout=timeout)

    with pytest.raises(mod.DeployError, match="503"):
        mod.deploy(
            **_deploy_kwargs(
                run,
                wait_timeout_seconds=600,
                monotonic=iter([0.0, 1.0, 601.0]).__next__,
            )
        )

    assert "cleanup delete" in capsys.readouterr().err


def test_post_cutover_list_failure_warns_without_failing_deploy(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A transient instances list failure after DNS cutover warns only."""
    mod = _load()
    base_run, _ = _fake_runner()

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Fail instances list after DNS has already moved to the new VM."""
        if args[:4] == ["gcloud", "compute", "instances", "list"]:
            return _proc(args, returncode=1, stderr="transient list error")
        return base_run(args, input_text=input_text, check=check, timeout=timeout)

    name = mod.deploy(**_deploy_kwargs(run))

    assert name is not None
    assert "could not list older gateways" in capsys.readouterr().err


def test_wait_healthy_passes_timeout_and_surfaces_probe_stderr() -> None:
    """Bound SSH attempts by the shared deadline and report the last error."""
    mod = _load()
    seen_timeouts: list[float | None] = []
    base_run, _ = _fake_runner()

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Record retry timeouts and return stderr on /admin/wait-healthy."""
        cmd = next(
            (a.removeprefix("--command=") for a in args if a.startswith("--command=")),
            "",
        )
        if "/healthz" in cmd:
            seen_timeouts.append(timeout)
            return _proc(args, stdout="200")
        if "--proxy-user" in cmd:
            seen_timeouts.append(timeout)
            return _proc(args, stdout="503" if len(seen_timeouts) == 2 else "407")
        if "/admin/wait-healthy" in cmd:
            seen_timeouts.append(timeout)
            return _proc(args, returncode=255, stderr="ssh handshake failed")
        return base_run(args, input_text=input_text, check=check, timeout=timeout)

    with pytest.raises(mod.DeployError, match="ssh handshake failed"):
        mod.deploy(
            **_deploy_kwargs(
                run,
                wait_timeout_seconds=120,
                monotonic=iter([0.0, 10.0, 20.0, 21.0, 40.0, 50.0, 130.0]).__next__,
            )
        )

    assert seen_timeouts == [90.0, 90.0, 80.0, 70.0]
    assert all(t is not None and 0 < t <= 90.0 for t in seen_timeouts)


def test_default_ports_match_terraform_locals() -> None:
    """Keep deploy script port defaults locked to infra/sandboxes/gateway.tf locals."""
    import inspect
    import re

    mod = _load()
    infra = Path(__file__).resolve().parents[3] / "infra" / "sandboxes"
    gateway_tf = (infra / "gateway.tf").read_text()
    variables_tf = (infra / "variables.tf").read_text()
    assert 'variable "gateway_inside_port"' not in variables_tf
    assert 'variable "gateway_outside_port"' not in variables_tf
    inside_match = re.search(r"\bgateway_inside_port\s*=\s*(\d+)", gateway_tf)
    outside_match = re.search(r"\bgateway_outside_port\s*=\s*(\d+)", gateway_tf)
    proxy_match = re.search(r"\bgateway_proxy_port\s*=\s*(\d+)", gateway_tf)
    assert proxy_match
    assert inside_match and outside_match
    expected_inside = int(inside_match.group(1))
    expected_outside = int(outside_match.group(1))
    params = inspect.signature(mod.deploy).parameters
    assert params["proxy_port"].default == int(proxy_match.group(1))
    assert params["inside_port"].default == expected_inside
    assert params["outside_port"].default == expected_outside
    captured: dict[str, Any] = {}

    def fake_deploy(**kwargs: Any) -> str | None:
        """Capture parsed CLI arguments without running a rollout."""
        captured.update(kwargs)
        return None

    original_deploy = mod.deploy
    mod.deploy = fake_deploy
    try:
        rc = mod.main(
            [
                "--project",
                "p",
                "--deployer-account",
                DEPLOYER,
                "--zone",
                "us-east1-b",
                "--group",
                "g",
                "--dns-zone",
                "dz",
                "--dns-name",
                "gw.internal.",
                "--image",
                IMAGE,
                "--repository",
                REPO,
                "--audience",
                AUDIENCE,
            ]
        )
    finally:
        mod.deploy = original_deploy
    assert rc == 0
    assert captured["deployer_account"] == DEPLOYER
    assert captured["proxy_port"] == int(proxy_match.group(1))
    assert captured["inside_port"] == expected_inside
    assert captured["outside_port"] == expected_outside


def _extract_metadata_from_file_values(args: list[str]) -> list[str]:
    """Collect every --metadata-from-file value in either flag syntax."""
    values: list[str] = []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--metadata-from-file":
            values.append(args[idx + 1])
            idx += 2
            continue
        if arg.startswith("--metadata-from-file="):
            values.append(arg.removeprefix("--metadata-from-file="))
        idx += 1
    return values


def test_create_instance_passes_all_metadata_in_one_flag() -> None:
    """Emit one --metadata-from-file flag preserving all keys and file contents."""
    mod = _load()
    startup_script = '#!/usr/bin/env bash\necho "a,b,c"\nprintf \'%s\\n\' "x,y"\n'
    template_metadata = {
        "enable-oslogin": "TRUE",
        "block-project-ssh-keys": "TRUE",
        "se-gateway-audience": AUDIENCE,
        "se-gateway-outside-port": "8080",
        "se-gateway-inside-port": "8443",
        "se-gateway-proxy-port": "8444",
        "se-gateway-proxy-control-port": "8082",
        "se-gateway-proxy-ca-secret": "projects/p/secrets/ge-sandbox-proxy-ca",
        "startup-script": startup_script,
    }
    expected = {**template_metadata, "se-gateway-image": IMAGE}
    recorded_args: list[list[str]] = []
    file_contents: dict[str, str] = {}

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Return template metadata and snapshot temp files before deletion."""
        if args[:4] == ["gcloud", "compute", "instance-templates", "describe"]:
            items = [{"key": k, "value": v} for k, v in template_metadata.items()]
            return _proc(
                args,
                stdout=json.dumps({"properties": {"metadata": {"items": items}}}),
            )
        recorded_args.append(args)
        for value in _extract_metadata_from_file_values(args):
            for entry in value.split(","):
                key, path = entry.split("=", 1)
                file_contents[key] = Path(path).read_text(encoding="utf-8")
        return _proc(args)

    mod._create_instance(
        run, "sandboxes-test", "us-east1-b", "se-gateway-tpl-1", "se-gateway-1", IMAGE
    )

    assert len(recorded_args) == 1
    meta_values = _extract_metadata_from_file_values(recorded_args[0])
    assert len(meta_values) == 1
    parsed_keys = [entry.split("=", 1)[0] for entry in meta_values[0].split(",")]
    assert parsed_keys == sorted(expected)
    assert file_contents == expected


def test_create_instance_uses_custom_delimiter_when_path_has_comma(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Switch to ^@^ delimiter when a temp file path contains a comma."""
    mod = _load()
    comma_home = tmp_path / "home,with,comma"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: comma_home))
    template_metadata = {
        "enable-oslogin": "TRUE",
        "startup-script": "echo 'a,b'\n",
    }
    expected = {**template_metadata, "se-gateway-image": IMAGE}
    captured_values: list[str] = []
    file_contents: dict[str, str] = {}

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Return template metadata and parse ^@^ entries before temp cleanup."""
        if args[:4] == ["gcloud", "compute", "instance-templates", "describe"]:
            items = [{"key": k, "value": v} for k, v in template_metadata.items()]
            return _proc(
                args,
                stdout=json.dumps({"properties": {"metadata": {"items": items}}}),
            )
        meta_values = _extract_metadata_from_file_values(args)
        captured_values.extend(meta_values)
        for value in meta_values:
            assert value.startswith("^@^")
            for entry in value.removeprefix("^@^").split("@"):
                key, path = entry.split("=", 1)
                file_contents[key] = Path(path).read_text(encoding="utf-8")
        return _proc(args)

    mod._create_instance(
        run, "sandboxes-test", "us-east1-b", "se-gateway-tpl-1", "se-gateway-1", IMAGE
    )

    assert len(captured_values) == 1
    assert file_contents == expected


def test_create_instance_uses_custom_delimiter_for_leading_caret() -> None:
    """Prefix ^@^ when the first metadata entry begins with a caret."""
    mod = _load()
    template_metadata = {"^caret^key": "val"}
    expected = {**template_metadata, "se-gateway-image": IMAGE}
    captured_values: list[str] = []
    file_contents: dict[str, str] = {}

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Return caret-prefixed key and verify ^@^ encoding preserves it."""
        if args[:4] == ["gcloud", "compute", "instance-templates", "describe"]:
            items = [{"key": k, "value": v} for k, v in template_metadata.items()]
            return _proc(
                args,
                stdout=json.dumps({"properties": {"metadata": {"items": items}}}),
            )
        meta_values = _extract_metadata_from_file_values(args)
        captured_values.extend(meta_values)
        for value in meta_values:
            assert value.startswith("^@^")
            for entry in value.removeprefix("^@^").split("@"):
                key, path = entry.split("=", 1)
                file_contents[key] = Path(path).read_text(encoding="utf-8")
        return _proc(args)

    mod._create_instance(
        run, "sandboxes-test", "us-east1-b", "se-gateway-tpl-1", "se-gateway-1", IMAGE
    )

    assert len(captured_values) == 1
    assert file_contents == expected


def test_create_instance_raises_when_no_safe_delimiter_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Raise DeployError if every delimiter candidate appears in metadata paths."""
    mod = _load()
    bad_home = tmp_path / "a,b@c|d:e;f~g"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: bad_home))
    called_create = False

    def run(
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Return template metadata and fail if instances create is invoked."""
        nonlocal called_create
        if args[:4] == ["gcloud", "compute", "instance-templates", "describe"]:
            return _proc(
                args,
                stdout=json.dumps(
                    {
                        "properties": {
                            "metadata": {
                                "items": [
                                    {"key": "se-gateway-audience", "value": AUDIENCE}
                                ]
                            }
                        }
                    }
                ),
            )
        called_create = True
        return _proc(args)

    with pytest.raises(mod.DeployError, match="delimiter"):
        mod._create_instance(
            run,
            "sandboxes-test",
            "us-east1-b",
            "se-gateway-tpl-1",
            "se-gateway-1",
            IMAGE,
        )
    assert not called_create


def test_every_ssh_call_passes_deployer_account() -> None:
    """Every gcloud compute ssh call passes --account matching deployer_account."""
    mod = _load()
    existing = [{"name": "se-gateway-us-east1-b-old1", "status": "RUNNING"}]
    run, calls = _fake_runner(existing_instances=existing)

    mod.deploy(**_deploy_kwargs(run))

    ssh_calls = [args for args, _ in calls if args[:3] == ["gcloud", "compute", "ssh"]]
    assert len(ssh_calls) == 6
    commands = [
        next(a.removeprefix("--command=") for a in args if a.startswith("--command="))
        for args in ssh_calls
    ]
    assert any("/healthz" in cmd for cmd in commands)
    assert any("--proxy-user" in cmd for cmd in commands)
    assert "python3 -" in commands
    assert any("/v1/boot" in cmd for cmd in commands)
    assert any("/admin/wait-healthy" in cmd for cmd in commands)
    assert "sudo -n docker kill --signal=USR1 sandbox-gateway" in commands
    assert all(f"--account={DEPLOYER}" in args for args in ssh_calls)


def test_identity_probe_script_sends_explicit_user_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Generated identity probe requests full ID token and sends User-Agent."""
    mod = _load()
    seen: list[tuple[urllib.request.Request, float | None]] = []

    class _FakeResponse:
        """Minimal context-managed response returned by fake urlopen."""

        def __init__(self, payload: bytes, status: int = 200) -> None:
            """Store fake response bytes and HTTP status code."""
            self._payload = payload
            self.status = status

        def __enter__(self) -> _FakeResponse:
            """Return self as the context manager value."""
            return self

        def __exit__(self, *args: object) -> None:
            """No-op context exit for fake response."""

        def read(self) -> bytes:
            """Return the stored fake response payload."""
            return self._payload

    def fake_urlopen(
        req: urllib.request.Request, timeout: float | None = None
    ) -> _FakeResponse:
        """Capture outbound requests and return canned metadata and API replies."""
        seen.append((req, timeout))
        if "metadata.google.internal" in req.full_url:
            return _FakeResponse(b"fake-id-token\n")
        return _FakeResponse(b"[]", status=200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    script = mod._identity_probe_script(AUDIENCE)

    exec(compile(script, "<identity-probe>", "exec"), {})

    assert len(seen) == 2
    meta_req, meta_timeout = seen[0]
    parsed_meta = urllib.parse.urlsplit(meta_req.full_url)
    assert parsed_meta.scheme == "http"
    assert parsed_meta.netloc == "metadata.google.internal"
    assert (
        parsed_meta.path
        == "/computeMetadata/v1/instance/service-accounts/default/identity"
    )
    assert urllib.parse.parse_qs(parsed_meta.query) == {
        "audience": [AUDIENCE],
        "format": ["full"],
    }
    assert meta_req.get_header("Metadata-flavor") == "Google"
    assert meta_timeout == 15
    probe_req, probe_timeout = seen[1]
    assert (
        probe_req.full_url == f"{AUDIENCE}/api/internal/sandbox-gateway/access-changes"
    )
    assert probe_req.get_method() == "POST"
    assert probe_req.data == b"[]"
    assert probe_req.get_header("Authorization") == "Bearer fake-id-token"
    assert probe_req.get_header("Content-type") == "application/json"
    assert probe_req.get_header("User-agent") == "se-sandbox-gateway-deploy/1.0"
    assert mod.IDENTITY_PROBE_USER_AGENT == "se-sandbox-gateway-deploy/1.0"
    assert probe_timeout == 30
    assert capsys.readouterr().out == "ok\n"
