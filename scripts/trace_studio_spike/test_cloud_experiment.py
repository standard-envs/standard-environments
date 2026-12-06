"""Verify host experiment stage gates with all processes and transport mocked."""

from __future__ import annotations

import hashlib
import importlib
import json
import socket
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.trace_studio_spike import cloud_experiment as control

COMMIT = "b" * 40
IMAGE = "sha256:" + "a" * 64
BASE = "sha256:" + "c" * 64


@pytest.fixture
def offline(monkeypatch, tmp_path):
    """Model only the experiment's fixed commands and exact owned-resource state."""
    root = tmp_path / "repo"
    source = root / control.SPIKE
    source.mkdir(parents=True)
    assets = tmp_path / "assets/xterm"
    assets.mkdir(parents=True)
    (assets / "xterm.js").write_bytes(b"synthetic JS")
    (assets / "xterm.css").write_bytes(b"synthetic CSS")
    manifest = {
        "base": {"image": "dev/base@" + BASE},
        "xterm": {
            "files": {
                "package/lib/xterm.js": hashlib.sha256(b"synthetic JS").hexdigest(),
                "package/css/xterm.css": hashlib.sha256(b"synthetic CSS").hexdigest(),
            }
        },
    }
    for name in (*control.SOURCE_FILES, "Dockerfile.phase2", *control.HOST_FILES):
        (source / name).write_text(
            json.dumps(manifest)
            if name == "phase2-assets.json"
            else "synthetic " + name
        )
    provenance = {
        "source_commit": COMMIT,
        "files": {
            f"source/{control.SPIKE / name}": hashlib.sha256(
                (source / name).read_bytes()
            ).hexdigest()
            for name in control.SOURCE_FILES
        },
    }
    provenance["files"]["Dockerfile.phase2"] = hashlib.sha256(
        (source / "Dockerfile.phase2").read_bytes()
    ).hexdigest()
    playwright, chromium = tmp_path / "playwright", tmp_path / "chromium"
    playwright.touch()
    chromium.touch()
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    launch = control.Launch(
        COMMIT, IMAGE, assets.parent, playwright, chromium, receipts
    )
    experiment = control.Experiment(launch, receipts)
    monkeypatch.setattr(control, "ROOT", root)
    monkeypatch.setattr(
        socket,
        "create_connection",
        Mock(side_effect=AssertionError("real network forbidden")),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        Mock(side_effect=AssertionError("real subprocess forbidden")),
    )
    state = {
        "service": False,
        "job": False,
        "pushed": False,
        "public": False,
        "revision": experiment.name + "-00001-a",
        "env": {},
        "browser": 0,
        "admission": 200,
        "admission_error": False,
        "iam": {},
        "receipt_error": False,
        "delete_error": False,
        "wrong_profile": False,
        "logs": [],
        "job_overrides": [],
    }
    actions, requests = [], []

    def result(args, stdout="", code=0, stderr=""):
        """Return the CLI's production subprocess result shape."""
        return subprocess.CompletedProcess(args, code, stdout, stderr)

    def absent(args):
        """Use a provider missing-resource error rather than a permission error."""
        return result(args, code=1, stderr="Cannot find resource")

    def read_env(path):
        """Read synthetic private temporary YAML without a parser dependency."""
        assert path.stat().st_mode & 0o777 == 0o600
        return {
            line.split(": ", 1)[0]: json.loads(line.split(": ", 1)[1])
            for line in path.read_text().splitlines()
        }

    def fake_run(args, **kwargs):
        """Emulate every fixed subprocess and reject any unrecognized command."""
        actions.append(tuple(args))
        assert "shell" not in kwargs
        if args[0] == "git":
            return result(args, COMMIT + "\n" if "rev-parse" in args else "")
        if args[0] == "docker":
            if args[1:3] == ["image", "inspect"]:
                return result(args, IMAGE + "\n")
            if args[1] == "run":
                assert "--network=none" in args and "--read-only" in args
                assert args[args.index("--entrypoint") + 1] == "/usr/local/bin/python"
                return result(args, json.dumps(provenance))
            if args[1] == "tag":
                assert args[2:] == [IMAGE, experiment.tag]
                return result(args)
            if args[1] == "push":
                state["pushed"] = True
                return result(args, "digest: " + IMAGE)
            if args[1:3] == ["image", "rm"]:
                assert args[3] == experiment.tag
                return result(args)
        if args[0] == "node":
            assert args == ["node", str(source / "browser-phase2.cjs")]
            assert kwargs["env"]["STA279_AUTHORIZED_SYNTHETIC_LAUNCH"] == "1"
            assert (
                kwargs["env"]["TRACE_SPIKE_RELAY_ORIGIN"]
                == f"https://{experiment.name}-fixture.a.run.app"
            )
            state["browser"] += 1
            return result(args)
        assert args[0] == "gcloud", args
        assert args[-3:] == ["--project", control.PROJECT, "--quiet"]
        a = args[1:-3]
        if a[:2] == ["projects", "describe"]:
            return result(args, "12345\n")
        if a[:4] == ["artifacts", "docker", "images", "describe"]:
            assert a[4] in {experiment.tag, experiment.repo + "@" + IMAGE}
            return result(args, IMAGE + "\n") if state["pushed"] else absent(args)
        if a[:4] == ["artifacts", "docker", "images", "delete"]:
            assert a[4] == experiment.repo + "@" + IMAGE
            assert experiment.name in experiment.repo.rsplit("/", 1)[1]
            state["pushed"] = False
            return result(args)
        if a[:2] == ["run", "deploy"]:
            assert a[2] == experiment.name
            assert "--invoker-iam-check" in a
            assert (
                a[a.index("--args=-m,scripts.trace_studio_spike.phase2,relay")]
                is not None
            )
            state["service"] = True
            state["env"] = read_env(Path(a[a.index("--env-vars-file") + 1]))
            return result(args)
        if a[:3] == ["run", "services", "update"]:
            assert a[3] == experiment.name
            if "--update-env-vars" in a:
                assert not state["public"] and "--invoker-iam-check" in a
                state["env"]["TRACE_SPIKE_RELAY_ORIGIN"] = a[
                    a.index("--update-env-vars") + 1
                ].split("=", 1)[1]
                state["revision"] = experiment.name + "-00002-b"
            else:
                assert "--no-invoker-iam-check" in a
                assert (
                    state["env"]["TRACE_SPIKE_RELAY_ORIGIN"]
                    == f"https://{experiment.name}-fixture.a.run.app"
                )
                state["public"] = True
            return result(args)
        if a[:3] == ["run", "services", "get-iam-policy"]:
            return result(args, json.dumps(state["iam"]))
        if a[:3] == ["run", "services", "describe"] and "--format=json" in a:
            container = {
                "image": experiment.repo + "@" + IMAGE,
                "command": ["/usr/local/bin/python"],
                "args": ["-m", "scripts.trace_studio_spike.phase2", "relay"],
                "env": [
                    {"name": key, "value": value} for key, value in state["env"].items()
                ],
            }
            if state["wrong_profile"]:
                container["image"] = "wrong/image@" + IMAGE
            return result(
                args,
                json.dumps(
                    {
                        "metadata": {
                            "name": experiment.name,
                            "annotations": {
                                "run.googleapis.com/invoker-iam-disabled": str(
                                    state["public"]
                                ).lower()
                            },
                        },
                        "spec": {
                            "template": {
                                "spec": {
                                    "containers": [container],
                                    "serviceAccountName": (
                                        f"ge-review-runner@{control.PROJECT}"
                                        ".iam.gserviceaccount.com"
                                    ),
                                }
                            }
                        },
                        "status": {
                            "url": f"https://{experiment.name}-fixture.a.run.app",
                            "latestReadyRevisionName": state["revision"],
                            "latestCreatedRevisionName": state["revision"],
                            "traffic": [
                                {"revisionName": state["revision"], "percent": 100}
                            ],
                        },
                    }
                ),
            )
        if a[:4] == ["beta", "run", "jobs", "create"]:
            assert a[4] == experiment.name
            assert "--sandbox-launcher" in a
            assert a[a.index("--tasks") + 1] == "1"
            assert a[a.index("--parallelism") + 1] == "1"
            assert a[a.index("--max-retries") + 1] == "0"
            job_env = read_env(Path(a[a.index("--env-vars-file") + 1]))
            assert "TRACE_SPIKE_BOOTSTRAP_TOKEN" not in job_env
            state["job"] = True
            state["job_profile"] = {
                "metadata": {"name": experiment.name},
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "run.googleapis.com/execution-environment": "gen2"
                            }
                        },
                        "spec": {
                            "parallelism": 1,
                            "taskCount": 1,
                            "template": {
                                "spec": {
                                    "containers": [
                                        {
                                            "image": experiment.repo + "@" + IMAGE,
                                            "command": ["/usr/local/bin/python"],
                                            "args": [
                                                "-m",
                                                "scripts.trace_studio_spike.phase2",
                                                "job",
                                            ],
                                            "sandboxLauncher": True,
                                            "env": [
                                                {"name": key, "value": value}
                                                for key, value in job_env.items()
                                            ],
                                        }
                                    ],
                                    "maxRetries": 0,
                                    "serviceAccountName": (
                                        f"ge-dev-plugin-run@{control.PROJECT}"
                                        ".iam.gserviceaccount.com"
                                    ),
                                    "timeoutSeconds": 900,
                                }
                            },
                        },
                    }
                },
            }
            return result(args)
        if a[:3] == ["run", "jobs", "describe"] and "--format=json" in a:
            assert a[3] == experiment.name and state["job"]
            profile = state["job_profile"]
            for path, value in state["job_overrides"]:
                target = profile
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
            return result(args, json.dumps(profile))
        if a[:3] == ["run", "jobs", "executions"] and a[3] == "list":
            assert a[a.index("--job") + 1] == experiment.name
            return result(args, "")
        if a[:3] == ["run", "jobs", "execute"]:
            return result(args, experiment.name + "-execution\n")
        if a[:4] == ["run", "jobs", "executions", "describe"]:
            if "value(metadata.name)" in a:
                return (
                    absent(args)
                    if not state["job"]
                    else result(args, experiment.name + "-execution\n")
                )
            if state["receipt_error"]:
                raise RuntimeError("mocked receipt failure")
            return result(args, "start\tend\t1\t0\n")
        if a[:4] == ["run", "jobs", "executions", "cancel"]:
            assert a[4] == experiment.name + "-execution"
            return result(args)
        if a[:2] == ["logging", "read"]:
            assert f'job_name="{experiment.name}"' in a[2]
            return result(args, json.dumps(state["logs"]))
        if a[:3] == ["run", "jobs", "delete"]:
            assert a[3] == experiment.name
            if state["delete_error"]:
                raise RuntimeError("mocked delete failure")
            state["job"] = False
            return result(args)
        if a[:3] == ["run", "revisions", "list"]:
            assert a[a.index("--service") + 1] == experiment.name
            return result(args, state["revision"] + "\nnot-owned-revision\n")
        if a[:3] == ["run", "services", "delete"]:
            assert a[3] == experiment.name
            state["service"] = False
            return result(args)
        if a[:3] in (
            ["run", "services", "describe"],
            ["run", "jobs", "describe"],
            ["run", "revisions", "describe"],
        ):
            assert a[3].startswith(experiment.name)
            exists = (
                state["service"]
                if a[1] == "services"
                else state["job"]
                if a[1] == "jobs"
                else False
            )
            return result(args, experiment.name + "\n") if exists else absent(args)
        raise AssertionError("Unrecognized offline command: " + str(args))

    def fake_open(request, *, timeout):
        """Return only status, refusing any attempt to consume readiness tickets."""
        requests.append((request.full_url, dict(request.header_items()), timeout))
        assert request.full_url.startswith(
            f"https://{experiment.name}-fixture.a.run.app/"
        )
        authorized = (
            request.get_header("X-trace-studio-bootstrap") == experiment.bootstrap
        )
        if request.full_url.endswith("/synthetic-revoke"):
            code = 200
        elif authorized:
            assert request.get_header("Origin") == control.APP_ORIGIN
            if state["admission_error"]:
                raise urllib.error.URLError("mocked admission deadline")
            code = state["admission"]
        else:
            code = 403
        response = Mock(status=code)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.side_effect = AssertionError(
            "readiness ticket body must be discarded"
        )
        return response

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        control.urllib.request, "build_opener", Mock(return_value=Mock(open=fake_open))
    )
    return experiment, state, actions, requests, provenance


def test_import_and_cli_are_inert_without_explicit_authority(monkeypatch, tmp_path):
    """Neither importing nor the default command may start a provider or browser."""
    run = Mock(side_effect=AssertionError("process forbidden"))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", run)
    monkeypatch.setattr(control.urllib.request, "build_opener", run)
    importlib.reload(control)
    with pytest.raises(SystemExit, match="2"):
        control.main(["--receipt-root", str(tmp_path / "must-not-exist")])
    assert not (tmp_path / "must-not-exist").exists()
    run.assert_not_called()


def test_authorized_flow_pins_source_private_origin_admission_and_cleanup(
    offline, capsys
):
    """A complete offline flow reaches browser only after every gate and deletes all."""
    experiment, state, actions, requests, _ = offline
    assert experiment.run() == 0
    assert state["browser"] == 1
    assert not any(state[key] for key in ("job", "service", "pushed"))
    rows = [
        json.loads(line)
        for line in (experiment.receipt_dir / "cloud-receipt.jsonl")
        .read_text()
        .splitlines()
    ]
    stages = [row["stage"] for row in rows]
    assert (
        next(row for row in rows if row["stage"] == "execution")["name"]
        == experiment.name + "-execution"
    )
    assert (
        stages.index("private_exact_profile_update")
        < stages.index("public_transport_enable")
        < stages.index("single_job_execution")
        < stages.index("isolation_admission")
        < stages.index("browser_result")
    )
    profiles = [row for row in rows if row["stage"] == "relay_profile"]
    assert [(row["public"], row["exact_profile"]) for row in profiles] == [
        (False, False),
        (False, True),
        (True, True),
    ]
    assert len([entry for entry in requests if entry[2] == 310]) == 1
    assert (
        len([args for args in actions if args[1:4] == ("run", "jobs", "execute")]) == 1
    )
    output = (
        capsys.readouterr().out
        + (experiment.receipt_dir / "cloud-receipt.jsonl").read_text()
    )
    assert experiment.bootstrap not in output and experiment.launcher not in output
    assert not any("add-iam-policy-binding" in args for args in actions)
    absent_resources = {
        row["stage"]: row["resource"]
        for row in rows
        if row["stage"].endswith("_absent")
    }
    assert absent_resources["job_absent"] == experiment.name
    assert absent_resources["relay_absent"] == experiment.name
    assert absent_resources["execution_absent"] == experiment.name + "-execution"
    assert absent_resources["revision_absent"] == state["revision"]
    assert absent_resources["image_absent"] == experiment.repo + "@" + IMAGE


@pytest.mark.parametrize("deadline", [False, True])
def test_no_browser_without_one_positive_isolation_admission(offline, deadline):
    """A refused or failed one-shot event wait tears down without opening Chromium."""
    experiment, state, _, requests, _ = offline
    state["admission"] = 503
    state["admission_error"] = deadline
    assert experiment.run() == 1
    assert state["browser"] == 0
    assert len([request for request in requests if request[2] == 310]) == 1
    assert not any(state[key] for key in ("job", "service", "pushed"))


@pytest.mark.parametrize(
    "failure", ["receipt_error", "delete_error", "disk_receipt_error"]
)
def test_independent_teardown_survives_receipt_and_delete_failures(
    offline, monkeypatch, failure
):
    """A failed receipt or deletion cannot skip later owned-resource deletes."""
    experiment, state, actions, _, _ = offline
    if failure == "disk_receipt_error":
        original = Path.open

        def failed_receipt(path, *args, **kwargs):
            """Fail only receipt writes after browser work."""
            if path.name == "cloud-receipt.jsonl" and state["browser"]:
                raise OSError("mocked receipt disk failure")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", failed_receipt)
    else:
        state[failure] = True
    assert experiment.run() == 1
    assert state["browser"] == 1
    assert any(args[1:5] == ("run", "jobs", "executions", "cancel") for args in actions)
    assert any(args[1:4] == ("run", "jobs", "delete") for args in actions)
    assert not state["service"] and not state["pushed"]
    assert any(args[:3] == ("docker", "image", "rm") for args in actions)


@pytest.mark.parametrize("bad_gate", ["iam", "wrong_profile"])
def test_private_gate_refuses_broad_iam_and_wrong_image_before_public(
    offline, bad_gate
):
    """A broad grant or wrong image prevents public transport and job launch."""
    experiment, state, actions, _, _ = offline
    state[bad_gate] = (
        {"bindings": [{"members": ["allUsers"]}]} if bad_gate == "iam" else True
    )
    assert experiment.run() == 1
    assert not state["public"] and state["browser"] == 0
    assert not any(args[1:5] == ("beta", "run", "jobs", "create") for args in actions)
    if bad_gate == "wrong_profile":
        assert state["service"] and experiment.cleanup_errors
        assert not any(args[1:4] == ("run", "services", "delete") for args in actions)
    else:
        assert not state["service"]
    assert not state["pushed"]


@pytest.mark.parametrize("mismatch", ["commit", "runtime", "host_in_runtime"])
def test_image_provenance_mismatch_refuses_all_provider_work(offline, mismatch):
    """A stale image or installed host controller fails before any cloud command."""
    experiment, _, actions, _, provenance = offline
    if mismatch == "commit":
        provenance["source_commit"] = "d" * 40
    elif mismatch == "runtime":
        provenance["files"][f"source/{control.SPIKE / 'phase2.py'}"] = "d" * 64
    else:
        provenance["files"][f"source/{control.SPIKE / 'cloud_experiment.py'}"] = (
            "d" * 64
        )
    assert experiment.run() == 1
    assert not any(args[0] in {"gcloud", "node"} for args in actions)


def test_refusal_receipts_keep_only_fixed_categories_and_boolean_checks(offline):
    """Provider logs cannot introduce raw reasons, credentials or arbitrary fields."""
    experiment, state, _, _, _ = offline
    state["logs"] = [
        {
            "jsonPayload": {
                "fixture": "isolation_refused",
                "reason": "checks_failed",
                "stage": "setgroups",
                "errno": "EPERM",
                "checks": {
                    "non_root": True,
                    "metadata_denied": False,
                    "credentials_absent": "secret",
                    "unexpected": "secret",
                },
                "raw": "secret",
            }
        },
        {
            "jsonPayload": {
                "fixture": "isolation_refused",
                "reason": "raw secret",
                "stage": "raw secret",
                "errno": "raw secret",
                "checks": {},
            }
        },
        {
            "jsonPayload": {
                "fixture": "isolation_refused",
                "reason": "command_failed",
                "stage": "setuid",
                "errno": "raw secret",
                "checks": {},
            }
        },
    ]
    assert experiment.run() == 0
    rows = [
        json.loads(line)
        for line in (experiment.receipt_dir / "cloud-receipt.jsonl")
        .read_text()
        .splitlines()
    ]
    records = next(
        row["records"] for row in rows if row["stage"] == "job_isolation_receipts"
    )
    assert records == [
        {
            "fixture": "isolation_refused",
            "reason": "checks_failed",
            "stage": "setgroups",
            "errno": "EPERM",
            "checks": {"non_root": True, "metadata_denied": False},
        },
        {"fixture": "isolation_refused", "checks": {}},
        {
            "fixture": "isolation_refused",
            "reason": "command_failed",
            "stage": "setuid",
            "checks": {},
        },
    ]
    assert "secret" not in json.dumps(records)


def test_control_requests_disable_ambient_proxy(monkeypatch, offline):
    """Configured ambient proxies cannot receive ephemeral readiness authority."""
    experiment, _, _, _, _ = offline
    experiment.origin = f"https://{experiment.name}-fixture.a.run.app"
    monkeypatch.setenv("HTTPS_PROXY", "http://ambient-proxy.invalid:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://ambient-proxy.invalid:8080")
    assert (
        experiment.status(
            "/synthetic-tickets",
            {
                "Origin": control.APP_ORIGIN,
                "X-Trace-Studio-Bootstrap": experiment.bootstrap,
            },
            timeout=310,
        )
        == 200
    )
    handlers = control.urllib.request.build_opener.call_args.args
    proxy_handlers = [
        handler
        for handler in handlers
        if isinstance(handler, control.urllib.request.ProxyHandler)
    ]
    assert len(proxy_handlers) == 1
    assert proxy_handlers[0].proxies == {}
    assert isinstance(handlers[0], control.urllib.request.ProxyHandler)
    assert isinstance(handlers[1], control.NoRedirect)


TASK = ("spec", "template", "spec", "template", "spec")
CONTAINER = (*TASK, "containers", 0)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("metadata", "name"), "not-owned"),
        (
            (
                "spec",
                "template",
                "metadata",
                "annotations",
                "run.googleapis.com/execution-environment",
            ),
            "gen1",
        ),
        (("spec", "template", "spec", "parallelism"), 2),
        (("spec", "template", "spec", "taskCount"), 2),
        ((*TASK, "maxRetries"), 1),
        ((*TASK, "timeoutSeconds"), 901),
        ((*TASK, "serviceAccountName"), "other@dev.iam.gserviceaccount.com"),
        ((*TASK, "volumes"), [{"secret": {"secretName": "unapproved"}}]),
        ((*TASK, "containers"), []),
        ((*CONTAINER, "image"), "unapproved/image@" + IMAGE),
        ((*CONTAINER, "command"), ["/bin/sh"]),
        ((*CONTAINER, "args"), ["-c", "echo unsafe"]),
        ((*CONTAINER, "sandboxLauncher"), False),
        ((*CONTAINER, "sandboxLauncher"), 1),
        ((*CONTAINER, "volumeMounts"), [{"mountPath": "/secrets"}]),
        (
            (*CONTAINER, "env"),
            [{"name": "TRACE_SPIKE_BOOTSTRAP_TOKEN", "value": "unapproved"}],
        ),
        ((*CONTAINER, "env", 0, "value"), "https://not-owned.run.app"),
        (
            (*CONTAINER, "env", 0, "valueFrom"),
            {"secretKeyRef": {"name": "unapproved", "key": "token"}},
        ),
        (
            (
                "spec",
                "template",
                "metadata",
                "annotations",
                "run.googleapis.com/secrets",
            ),
            "unapproved",
        ),
    ],
)
def test_effective_job_drift_refuses_execution_and_deletes_owned_resources(
    offline, path, value
):
    """A provider-effective job mismatch never executes or reaches the browser."""
    experiment, state, actions, _, _ = offline
    state["job_overrides"] = [(path, value)]
    assert experiment.run() == 1
    assert state["browser"] == 0
    assert any(
        args[1:4] == ("run", "jobs", "describe") and "--format=json" in args
        for args in actions
    )
    assert not any(args[1:4] == ("run", "jobs", "execute") for args in actions)
    ownership_lost = path in {
        ("metadata", "name"),
        (*TASK, "containers"),
        (*CONTAINER, "image"),
        (*CONTAINER, "command"),
        (*CONTAINER, "args"),
        (*CONTAINER, "env"),
    }
    assert (
        any(args[1:4] == ("run", "jobs", "delete") for args in actions)
        is not ownership_lost
    )
    assert state["job"] is ownership_lost
    if ownership_lost:
        assert experiment.cleanup_errors
    assert not state["service"] and not state["pushed"]


@pytest.mark.parametrize("timeout", [900, "900"])
def test_effective_job_timeout_accepts_only_expected_provider_number(offline, timeout):
    """Both provider numeric representations retain the exact approved deadline."""
    experiment, state, actions, _, _ = offline
    state["job_overrides"] = [((*TASK, "timeoutSeconds"), timeout)]
    assert experiment.run() == 0
    stages = [
        json.loads(line)["stage"]
        for line in (experiment.receipt_dir / "cloud-receipt.jsonl")
        .read_text()
        .splitlines()
    ]
    assert stages.index("job_profile_verify") < stages.index("single_job_execution")
    assert any(args[1:4] == ("run", "jobs", "execute") for args in actions)


def test_relative_existing_asset_root_refuses_before_provider_work(
    offline, monkeypatch
):
    """Relative assets can hash correctly but must refuse before launching anything."""
    from dataclasses import replace

    experiment, _, actions, _, _ = offline
    monkeypatch.chdir(experiment.launch.asset_root.parent)
    experiment.launch = replace(experiment.launch, asset_root=Path("assets"))
    assert experiment.run() == 1
    assert not any(args[0] in {"gcloud", "node"} for args in actions)


@pytest.mark.parametrize("kind", ["service", "job"])
@pytest.mark.parametrize("foreign", [False, True])
def test_ambiguous_create_deletes_only_exact_owned_profile(
    offline, monkeypatch, kind, foreign
):
    """A failed create may leave an owned resource or an unrelated collision."""
    experiment, state, actions, _, _ = offline
    original = experiment.cloud

    def cloud(*args, stage, **kwargs):
        """Simulate the response being lost after a resource becomes visible."""
        result = original(*args, stage=stage, **kwargs)
        if stage == ("relay_create" if kind == "service" else "job_create"):
            if foreign:
                if kind == "service":
                    state["env"]["TRACE_SPIKE_LAUNCHER_TOKEN"] = "unrelated"
                else:
                    env = state["job_profile"]["spec"]["template"]["spec"]["template"][
                        "spec"
                    ]["containers"][0]["env"]
                    for entry in env:
                        if entry["name"] == "TRACE_SPIKE_LAUNCHER_TOKEN":
                            entry["value"] = "unrelated"
            raise RuntimeError("mocked lost create response")
        return result

    monkeypatch.setattr(experiment, "cloud", cloud)
    assert experiment.run() == 1
    assert state[kind] is foreign
    assert (
        any(args[1:4] == ("run", kind + "s", "delete") for args in actions)
        is not foreign
    )
    if foreign:
        assert experiment.cleanup_errors


@pytest.mark.parametrize("partial_receipt", [False, True])
def test_unattested_registry_collision_is_never_deleted(
    offline, monkeypatch, partial_receipt
):
    """A visible tag without matching push receipt must not authorize deletion."""
    experiment, state, actions, _, _ = offline
    original = experiment.cmd

    def cmd(args, *, stage, **kwargs):
        """Lose the push response after a tag becomes visible."""
        result = original(args, stage=stage, **kwargs)
        if stage == "registry_push":
            return subprocess.CompletedProcess(
                args, 1, "digest: " + IMAGE if partial_receipt else "", "lost response"
            )
        return result

    monkeypatch.setattr(experiment, "cmd", cmd)
    assert experiment.run() == 1
    assert state["pushed"]
    assert not any(
        args[1:5] == ("artifacts", "docker", "images", "delete") for args in actions
    )
    assert experiment.cleanup_errors


def test_controller_keeps_only_exact_numeric_identity_on_refusal(offline):
    """The host receipt keeps numeric evidence, never arbitrary provider fields."""
    experiment, state, actions, _, _ = offline
    identity = {"uid": [0, 0, 0], "gid": [1, 1, 1], "groups": [0], "sandbox_id": 65534}
    base = {
        "fixture": "isolation_refused",
        "reason": "command_failed",
        "stage": "identity_assert",
        "errno": None,
        "checks": {},
    }
    state["logs"] = [
        {"jsonPayload": {**base, "identity": identity}},
        {"jsonPayload": {**base, "identity": {**identity, "groups": ["secret"]}}},
        {"jsonPayload": {**base, "stage": "home", "identity": identity}},
    ]
    assert experiment.run() == 0
    log_read = next(args for args in actions if args[1:3] == ("logging", "read"))
    assert "jsonPayload.identity" in log_read[log_read.index("--format") + 1]
    rows = [
        json.loads(line)
        for line in (experiment.receipt_dir / "cloud-receipt.jsonl")
        .read_text()
        .splitlines()
    ]
    records = next(
        row["records"] for row in rows if row["stage"] == "job_isolation_receipts"
    )
    assert records == [{**base, "identity": identity}, base, {**base, "stage": "home"}]


def test_duration_receipt_failure_cannot_report_acceptance(offline, monkeypatch):
    """A failed duration receipt must make the final recorded acceptance false."""
    experiment, _, _, _, _ = offline
    original = experiment.event

    def event(stage, **values):
        """Model a failed write of the duration receipt only."""
        if stage == "duration":
            experiment.receipt_failed = True
        original(stage, **values)

    monkeypatch.setattr(experiment, "event", event)
    assert experiment.run() == 1
    rows = [
        json.loads(line)
        for line in (experiment.receipt_dir / "cloud-receipt.jsonl")
        .read_text()
        .splitlines()
    ]
    assert rows[-1]["stage"] == "experiment_end" and rows[-1]["acceptance"] is False


@pytest.mark.parametrize("sink", ["stdout", "disk"])
def test_final_receipt_write_failure_never_publishes_true_acceptance(
    offline, monkeypatch, capsys, sink
):
    """A failed final sink must not leave a successful receipt in the other sink."""
    import builtins

    experiment, _, _, _, _ = offline
    finishing = False
    original_event, original_print, original_open = (
        experiment.event,
        builtins.print,
        Path.open,
    )

    def event(stage, **values):
        """Arm only after the complete duration receipt."""
        nonlocal finishing
        original_event(stage, **values)
        if stage == "duration":
            finishing = True

    def print_receipt(*args, **kwargs):
        """Fail the final stdout write only."""
        if finishing and sink == "stdout":
            raise OSError("mocked final stdout failure")
        original_print(*args, **kwargs)

    def open_receipt(path, mode="r", *args, **kwargs):
        """Fail the final file write only, regardless of staging implementation."""
        if finishing and sink == "disk" and ("a" in mode or "w" in mode):
            raise OSError("mocked final file failure")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(experiment, "event", event)
    monkeypatch.setattr(builtins, "print", print_receipt)
    monkeypatch.setattr(Path, "open", open_receipt)
    assert experiment.run() == 1
    stdout = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    persisted = [
        json.loads(line)
        for line in (experiment.receipt_dir / "cloud-receipt.jsonl")
        .read_text()
        .splitlines()
    ]
    assert not any(row.get("acceptance") is True for row in stdout + persisted)


def test_final_receipt_replace_failure_removes_staged_acceptance(
    offline, monkeypatch, capsys
):
    """A failed atomic replacement must leave no successful receipt or staged file."""
    experiment, _, _, _, _ = offline
    pending = experiment.receipt_dir / ".cloud-receipt.finalizing"
    receipt = experiment.receipt_dir / "cloud-receipt.jsonl"
    original_replace = Path.replace

    def replace(path, target):
        """Fail only the final replacement after successful staging."""
        if path == pending:
            assert target == receipt
            assert json.loads(path.read_text().splitlines()[-1])["acceptance"] is True
            raise OSError("mocked final replacement failure")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    assert experiment.run() == 1
    stdout = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    persisted = [json.loads(line) for line in receipt.read_text().splitlines()]
    assert not any(row.get("acceptance") is True for row in stdout + persisted)
    assert not pending.exists()


def test_success_acceptance_is_only_in_authoritative_file(offline, capsys):
    """Stdout points at the receipt without independently claiming acceptance."""
    experiment, _, _, _, _ = offline
    assert experiment.run() == 0
    stdout = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    persisted = [
        json.loads(line)
        for line in (experiment.receipt_dir / "cloud-receipt.jsonl")
        .read_text()
        .splitlines()
    ]
    assert stdout[-1]["acceptance_source"] == "cloud-receipt.jsonl"
    assert "acceptance" not in stdout[-1]
    assert (
        persisted[-1]["stage"] == "experiment_end"
        and persisted[-1]["acceptance"] is True
    )
