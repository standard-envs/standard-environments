"""Unit tests for scripts/aws_batch_estate.py's CLI logic, stubbing terraform."""

import configparser
import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "aws_batch_estate.py"


def _load():
    spec = importlib.util.spec_from_file_location("aws_batch_estate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_worker_profile_refuses_credentials_from_another_account(tmp_path, monkeypatch):
    """Codex PR 248: ~/.aws/credentials may still hold the suspended account's key."""
    estate = _load()
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    config = configparser.RawConfigParser()
    config[estate.WORKER] = {
        "aws_access_key_id": "AKIAOLD",
        "aws_secret_access_key": "old",
    }
    with (home / ".aws" / "credentials").open("w") as file:
        config.write(file)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    # boto3.Session(profile_name=WORKER).client("sts").get_caller_identity()
    monkeypatch.setattr(
        estate.boto3,
        "Session",
        lambda **kwargs: SimpleNamespace(
            client=lambda name: SimpleNamespace(
                get_caller_identity=lambda: {"Account": "304104589301"}
            )
        ),
    )
    iam = SimpleNamespace(
        list_access_keys=lambda **kwargs: {"AccessKeyMetadata": []},
        create_access_key=lambda **kwargs: pytest.fail("must not mint a key"),
    )
    session = SimpleNamespace(client=lambda name: iam)
    with pytest.raises(SystemExit, match="304104589301"):
        estate.worker_profile(session, "076463784618")


def test_plan_only_never_applies_the_bootstrap_plan(tmp_path, monkeypatch):
    """Codex PR 248: on a fresh account `global --plan-only` still applied the
    bucket, user, policy and service-linked role through the local-state path."""
    estate = _load()
    module = tmp_path / "global"
    module.mkdir()
    (module / "backend.tf").write_text("terraform {}\n")
    monkeypatch.setattr(estate, "GLOBAL", module)
    calls: list[str] = []
    monkeypatch.setattr(
        estate, "terraform", lambda _module, _work, *args: calls.append(args[0])
    )
    monkeypatch.setattr(estate, "plan_summary", lambda *args, **kwargs: {})

    class Missing(Exception):
        pass

    def head_bucket(**kwargs):
        raise Missing()

    s3 = SimpleNamespace(
        head_bucket=head_bucket, exceptions=SimpleNamespace(ClientError=Missing)
    )
    work = tmp_path / "work"
    work.mkdir()
    estate.bootstrap_global(
        SimpleNamespace(client=lambda name: s3),
        "076463784618",
        "us-east-2",
        ["us-east-2"],
        work,
        plan_only=True,
    )
    assert "apply" not in calls
    assert "plan" in calls
    assert (module / "backend.tf").exists()


def test_backend_args_enables_s3_state_locking():
    """229c: the S3 backend must use native lockfile locking, not DynamoDB."""
    estate = _load()
    args = estate.backend_args("bucket", "key", "us-east-2")
    assert "-backend-config=use_lockfile=true" in args


def test_global_reconfigures_existing_backend_with_the_lockfile_flag(
    tmp_path, monkeypatch
):
    """229c: an existing checkout must pick up the lockfile flag without manual
    intervention, so every init on the S3 path always carries -reconfigure."""
    estate = _load()
    module = tmp_path / "global"
    module.mkdir()
    (module / "backend.tf").write_text("terraform {}\n")
    monkeypatch.setattr(estate, "GLOBAL", module)
    calls: list[tuple] = []
    monkeypatch.setattr(
        estate, "terraform", lambda _module, _work, *args, **kwargs: calls.append(args)
    )
    monkeypatch.setattr(estate, "plan_summary", lambda *args, **kwargs: {})
    s3 = SimpleNamespace(
        head_bucket=lambda **kwargs: None,
        exceptions=SimpleNamespace(ClientError=Exception),
    )
    work = tmp_path / "work"
    work.mkdir()
    estate.bootstrap_global(
        SimpleNamespace(client=lambda name: s3),
        "076463784618",
        "us-east-2",
        ["us-east-2"],
        work,
    )
    reconfigure_calls = [c for c in calls if c[0] == "init" and "-reconfigure" in c]
    assert reconfigure_calls, "the S3-backend init must reconfigure every run"
    assert any("-backend-config=use_lockfile=true" in c for c in reconfigure_calls), (
        "the reconfiguring init must carry the lockfile backend arg"
    )


def test_bootstrap_global_recovers_in_place_when_the_role_already_exists(
    tmp_path, monkeypatch
):
    """229c: by the time a printed command reached the operator, the finally
    block had already restored the S3 backend.tf, so it never worked. Recover
    in place instead: import into the still-active local state, re-plan,
    re-check plan_summary, and apply the fresh plan."""
    estate = _load()
    module = tmp_path / "global"
    module.mkdir()
    (module / "backend.tf").write_text("terraform {}\n")
    monkeypatch.setattr(estate, "GLOBAL", module)
    calls: list[str] = []
    apply_attempts = {"count": 0}

    def fake_terraform(_module, _work, *args, **kwargs):
        calls.append(args[0])
        if args[0] == "show":
            return json.dumps({"resource_changes": []})
        return ""

    def fake_terraform_stream(_module, _work, *args):
        calls.append(args[0])
        apply_attempts["count"] += 1
        if apply_attempts["count"] == 1:
            raise subprocess.CalledProcessError(
                1,
                args,
                output=(
                    "Error: InvalidInput: Service role name "
                    "AWSServiceRoleForEC2Fleet has been taken"
                ),
            )
        return ""

    monkeypatch.setattr(estate, "terraform", fake_terraform)
    monkeypatch.setattr(estate, "terraform_stream", fake_terraform_stream)

    class Missing(Exception):
        pass

    s3 = SimpleNamespace(
        head_bucket=lambda **kwargs: (_ for _ in ()).throw(Missing()),
        exceptions=SimpleNamespace(ClientError=Missing),
    )
    work = tmp_path / "work"
    work.mkdir()
    estate.bootstrap_global(
        SimpleNamespace(client=lambda name: s3),
        "076463784618",
        "us-east-2",
        ["us-east-2"],
        work,
    )
    # Only the recovery prefix is asserted; the state migration and re-apply
    # against S3 that follow are pre-existing behavior.
    assert calls[:8] == [
        "init",
        "plan",
        "show",
        "apply",
        "import",
        "plan",
        "show",
        "apply",
    ]
    # the backend.tf swap is always undone once recovery finishes
    assert (module / "backend.tf").exists()
    assert not (module / "backend_override.tf").exists()


def test_bootstrap_global_reports_the_import_error_when_recovery_fails(
    tmp_path, monkeypatch
):
    """229c: if the automatic import itself fails, surface why and point at
    the one remaining fix (rerun `global`), not a shell command that a
    restored backend.tf has already made stale."""
    estate = _load()
    module = tmp_path / "global"
    module.mkdir()
    (module / "backend.tf").write_text("terraform {}\n")
    monkeypatch.setattr(estate, "GLOBAL", module)

    def fake_terraform(_module, _work, *args, **kwargs):
        if args[0] == "import":
            raise subprocess.CalledProcessError(
                1, args, stderr="Error: role not found for import"
            )
        if args[0] == "show":
            return json.dumps({"resource_changes": []})
        return ""

    def fake_terraform_stream(_module, _work, *args):
        raise subprocess.CalledProcessError(
            1,
            args,
            output=(
                "Error: InvalidInput: Service role name "
                "AWSServiceRoleForEC2Fleet has been taken"
            ),
        )

    monkeypatch.setattr(estate, "terraform", fake_terraform)
    monkeypatch.setattr(estate, "terraform_stream", fake_terraform_stream)

    class Missing(Exception):
        pass

    s3 = SimpleNamespace(
        head_bucket=lambda **kwargs: (_ for _ in ()).throw(Missing()),
        exceptions=SimpleNamespace(ClientError=Missing),
    )
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(SystemExit, match="role not found for import"):
        estate.bootstrap_global(
            SimpleNamespace(client=lambda name: s3),
            "076463784618",
            "us-east-2",
            ["us-east-2"],
            work,
        )
    assert (module / "backend.tf").exists()
    assert not (module / "backend_override.tf").exists()


def test_terraform_stream_prints_each_line_as_it_arrives(monkeypatch):
    """229c: capture=True buffered a multi-minute apply until it exited."""
    estate = _load()
    events: list[tuple] = []

    def line_generator():
        for text in ("Applying...\n", "Still applying... [10s]\n", "Apply complete\n"):
            events.append(("yielded", text))
            yield text

    class FakeProcess:
        stdout = line_generator()
        returncode = 0

        def wait(self):
            events.append(("waited", None))

    monkeypatch.setattr(
        estate.subprocess, "Popen", lambda *args, **kwargs: FakeProcess()
    )
    monkeypatch.setattr(
        "builtins.print", lambda *args, **kwargs: events.append(("printed", args))
    )
    output = estate.terraform_stream(Path("mod"), Path("work"), "apply")
    assert output == "Applying...\nStill applying... [10s]\nApply complete\n"
    wait_index = next(i for i, e in enumerate(events) if e[0] == "waited")
    printed = [i for i, e in enumerate(events) if e[0] == "printed"]
    assert len(printed) == 3
    assert all(i < wait_index for i in printed), (
        "every line must print before the process is waited on, not after"
    )


def test_terraform_stream_raises_with_the_full_output_on_failure(monkeypatch):
    """229c: the buffered detection logic (EC2_FLEET_ROLE_TAKEN) still needs
    the complete output even though it now streams."""
    estate = _load()

    class FakeProcess:
        stdout = iter(["Error: something bad\n", "Error: detail line\n"])
        returncode = 1

        def wait(self):
            return None

    monkeypatch.setattr(
        estate.subprocess, "Popen", lambda *args, **kwargs: FakeProcess()
    )
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        estate.terraform_stream(Path("mod"), Path("work"), "apply")
    assert "Error: something bad" in excinfo.value.output
    assert "Error: detail line" in excinfo.value.output


def test_region_settings_refuse_a_legacy_image_map():
    from ge_core.aws_batch.models import RegionConfig

    with pytest.raises(ValueError, match="legacy image map"):
        RegionConfig.model_validate(
            {
                "region": "us-east-2",
                "bucket": "bucket",
                "agent_queue": "aq",
                "grader_queue": "gq",
                "agent_template": "at",
                "grader_template": "gt",
                "agent_definition": "ad",
                "grader_definition": "gd",
                "subnets": {"az": "subnet"},
                "instance_types": ["m6i.xlarge"],
                "runner_image": "image",
                "images": {"env:test": "old-mirror"},
            }
        )


def _change(address, resource_type, actions, after=None):
    return {
        "address": address,
        "type": resource_type,
        "change": {"actions": actions, "after": after or {}},
    }


def _stub_show(document, monkeypatch, estate):
    monkeypatch.setattr(
        estate, "terraform", lambda *args, **kwargs: json.dumps(document)
    )


def test_plan_summary_refuses_a_quota_request(tmp_path, monkeypatch):
    """229c: quotas are read, never requested (principal, 2026-09-08)."""
    estate = _load()
    plan = tmp_path / "plan.tfplan"
    plan.write_text("placeholder")
    _stub_show(
        {
            "resource_changes": [
                _change(
                    "aws_servicequotas_template.x",
                    "aws_servicequotas_template",
                    ["create"],
                )
            ]
        },
        monkeypatch,
        estate,
    )
    with pytest.raises(SystemExit) as excinfo:
        estate.plan_summary(tmp_path, tmp_path, plan, "us-east-2")
    assert "aws_servicequotas_template.x" in str(excinfo.value)
    assert not plan.exists()


def test_plan_summary_refuses_a_support_case(tmp_path, monkeypatch):
    """229c: no support cases opened on our behalf."""
    estate = _load()
    plan = tmp_path / "plan.tfplan"
    plan.write_text("placeholder")
    _stub_show(
        {
            "resource_changes": [
                _change("aws_support_case.x", "aws_support_case", ["create"])
            ]
        },
        monkeypatch,
        estate,
    )
    with pytest.raises(SystemExit) as excinfo:
        estate.plan_summary(tmp_path, tmp_path, plan, "us-east-2")
    assert "aws_support_case.x" in str(excinfo.value)
    assert not plan.exists()


def test_plan_summary_refuses_a_foreign_region_resource(tmp_path, monkeypatch):
    """229c: one region only; a plan may not target another."""
    estate = _load()
    plan = tmp_path / "plan.tfplan"
    plan.write_text("placeholder")
    _stub_show(
        {
            "resource_changes": [
                _change(
                    "aws_instance.x",
                    "aws_instance",
                    ["create"],
                    after={"region": "eu-west-1"},
                )
            ]
        },
        monkeypatch,
        estate,
    )
    with pytest.raises(SystemExit) as excinfo:
        estate.plan_summary(tmp_path, tmp_path, plan, "us-east-2")
    assert "eu-west-1" in str(excinfo.value)
    assert not plan.exists()


def test_plan_summary_allows_an_in_region_resource(tmp_path, monkeypatch):
    """229c: the guard must not false-positive on ordinary in-region changes."""
    estate = _load()
    plan = tmp_path / "plan.tfplan"
    plan.write_text("placeholder")
    _stub_show(
        {
            "resource_changes": [
                _change(
                    "aws_instance.x",
                    "aws_instance",
                    ["create"],
                    after={"region": "us-east-2"},
                )
            ]
        },
        monkeypatch,
        estate,
    )
    summary = estate.plan_summary(tmp_path, tmp_path, plan, "us-east-2")
    assert summary["actions"] == {"create": 1}
    assert plan.exists()


@pytest.mark.parametrize(
    "field,flag",
    [
        ("runner_image", "--runner-image"),
        ("egress_sidecar_image", "--egress-sidecar-image"),
    ],
)
def test_plan_refuses_implicit_cutover_from_legacy_images(
    tmp_path, monkeypatch, field, flag
):
    estate = _load()
    monkeypatch.setattr(estate, "ESTATES", tmp_path)
    monkeypatch.setattr("sys.argv", ["estate", "plan", "--regions", "us-east-2"])
    client = SimpleNamespace(
        get_caller_identity=lambda: {"Account": "076463784618"},
        describe_regions=lambda: {"Regions": [{"RegionName": "us-east-2"}]},
    )
    session = SimpleNamespace(
        client=lambda name: client, get_available_regions=lambda name: ["us-east-2"]
    )
    monkeypatch.setattr(estate.boto3, "Session", lambda **kwargs: session)
    calls = []

    def terraform(module, work, *args, **kwargs):
        calls.append(args[0])
        return json.dumps(
            {
                "configuration": {
                    "value": {
                        field: "account.dkr.ecr.us-east-2.amazonaws.com/ge@sha256:old"
                    }
                }
            }
        )

    monkeypatch.setattr(estate, "terraform", terraform)
    with pytest.raises(SystemExit, match=flag):
        estate.main()
    assert "plan" not in calls


def test_registry_configuration_exports_as_reloadable_json(tmp_path, monkeypatch):
    import sys

    estate = _load()
    account = "076463784618"
    registry_file = tmp_path / "registry.json"
    registry_file.write_text(
        json.dumps({"audience": "test", "puller_service_account": "puller"})
    )
    monkeypatch.setattr(estate, "ESTATES", tmp_path)
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "outputs", "--registry-config", str(registry_file)]
    )
    client = SimpleNamespace(
        get_caller_identity=lambda: {"Account": account},
        describe_regions=lambda: {"Regions": [{"RegionName": "us-east-2"}]},
    )
    monkeypatch.setattr(
        estate.boto3,
        "Session",
        lambda **kwargs: SimpleNamespace(
            client=lambda name: client, get_available_regions=lambda name: ["us-east-2"]
        ),
    )
    monkeypatch.setattr(
        estate,
        "terraform",
        lambda *args, **kwargs: json.dumps(
            {
                "configuration": {"value": {"region": "us-east-2"}},
            }
        ),
    )
    estate.main()
    from ge_core.aws_batch.models import RegistrySettings

    exported = json.loads((tmp_path / account / "configuration.json").read_text())
    registry = RegistrySettings.model_validate(exported["registry"])
    assert registry.authorized_regions == ["us-east-2"]


@pytest.mark.parametrize("flag", ["--runner-digest", "--egress-sidecar-digest"])
def test_removed_legacy_digest_flags_refuse_before_cloud_access(monkeypatch, flag):
    estate = _load()
    monkeypatch.setattr("sys.argv", ["estate", "plan", flag, "sha256:" + "a" * 64])
    monkeypatch.setattr(
        estate.boto3, "Session", lambda **kwargs: pytest.fail("unexpected cloud access")
    )
    with pytest.raises(SystemExit) as exc:
        estate.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("missing_role", ["runner", "egress_sidecar"])
@pytest.mark.parametrize("missing_value", [None, "", "absent"])
@pytest.mark.parametrize("existing_other", [False, True])
def test_plan_requires_both_images_when_enabling_or_cutting_over(
    tmp_path, monkeypatch, missing_role, missing_value, existing_other
):
    estate = _load()
    monkeypatch.setattr(estate, "ESTATES", tmp_path)
    other = "egress_sidecar" if missing_role == "runner" else "runner"
    central = "us-east1-docker.pkg.dev/project/ge/image@sha256:" + "a" * 64
    current = {}
    if missing_value != "absent":
        current[missing_role + "_image"] = missing_value
    argv = ["estate", "plan", "--regions", "us-east-2"]
    if existing_other:
        current[other + "_image"] = central
    else:
        current[other + "_image"] = (
            "account.dkr.ecr.us-east-2.amazonaws.com/ge@sha256:old"
        )
        argv.extend(["--" + other.replace("_", "-") + "-image", central])
    monkeypatch.setattr("sys.argv", argv)
    client = SimpleNamespace(
        get_caller_identity=lambda: {"Account": "076463784618"},
        describe_regions=lambda: {"Regions": [{"RegionName": "us-east-2"}]},
    )
    monkeypatch.setattr(
        estate.boto3,
        "Session",
        lambda **kwargs: SimpleNamespace(
            client=lambda name: client, get_available_regions=lambda name: ["us-east-2"]
        ),
    )
    calls = []

    def terraform(module, work, *args, **kwargs):
        calls.append(args[0])
        return json.dumps({"configuration": {"value": current}})

    monkeypatch.setattr(estate, "terraform", terraform)
    monkeypatch.setattr(estate, "plan_summary", lambda *args, **kwargs: {})
    with pytest.raises(
        SystemExit, match="--" + missing_role.replace("_", "-") + "-image"
    ):
        estate.main()
    assert "plan" not in calls
    assert not list(tmp_path.rglob("variables.auto.tfvars.json"))


@pytest.mark.parametrize("configured", [False, True, "explicit-cutover"])
def test_plan_preserves_empty_bootstrap_and_complete_central_configuration(
    tmp_path, monkeypatch, configured
):
    estate = _load()
    monkeypatch.setattr(estate, "ESTATES", tmp_path)
    monkeypatch.setattr("sys.argv", ["estate", "plan"])
    central = "us-east1-docker.pkg.dev/project/ge/image@sha256:" + "a" * 64
    current = (
        {role + "_image": central for role in ["runner", "egress_sidecar"]}
        if configured
        else {}
    )
    if configured == "explicit-cutover":
        current = {
            role + "_image": "account.dkr.ecr.us-east-2.amazonaws.com/ge@sha256:old"
            for role in ["runner", "egress_sidecar"]
        }
        monkeypatch.setattr(
            "sys.argv",
            [
                "estate",
                "plan",
                "--runner-image",
                central,
                "--egress-sidecar-image",
                central,
            ],
        )
    client = SimpleNamespace(
        get_caller_identity=lambda: {"Account": "076463784618"},
        describe_regions=lambda: {"Regions": [{"RegionName": "us-east-2"}]},
    )
    monkeypatch.setattr(
        estate.boto3,
        "Session",
        lambda **kwargs: SimpleNamespace(
            client=lambda name: client, get_available_regions=lambda name: ["us-east-2"]
        ),
    )
    calls = []

    def terraform(module, work, *args, **kwargs):
        calls.append(args[0])
        return json.dumps({"configuration": {"value": current}})

    monkeypatch.setattr(estate, "terraform", terraform)
    monkeypatch.setattr(estate, "plan_summary", lambda *args, **kwargs: {})
    estate.main()
    assert calls.count("plan") == 1
    variables = json.loads(
        next(tmp_path.rglob("variables.auto.tfvars.json")).read_text()
    )
    for role in ["runner", "egress_sidecar"]:
        assert variables.get(role + "_image") == (central if configured else None)


def test_terraform_runs_the_mise_pinned_binary_not_path(monkeypatch, tmp_path) -> None:
    """Both runners call Terraform through mise.lock's pin, resolved from this checkout
    wherever the script runs, so a Homebrew upgrade cannot change the version."""
    estate = _load()
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(argv, *, env, **_kwargs):
        """Record the argv and environment `terraform()` would run."""
        seen.append((argv, env))
        return SimpleNamespace(stdout="")

    class FakePopen:
        """A finished, silent process recording what `terraform_stream()` ran."""

        def __init__(self, argv, *, env, **_kwargs):
            """Record the argv and environment."""
            seen.append((argv, env))
            self.stdout = iter(())
            self.returncode = 0

        def wait(self):
            """Exit at once; the return code is already 0."""
            return 0

    monkeypatch.setattr(estate.subprocess, "run", fake_run)
    monkeypatch.setattr(estate.subprocess, "Popen", FakePopen)

    estate.terraform(estate.REGION, tmp_path, "plan")
    estate.terraform_stream(estate.REGION, tmp_path, "apply")

    for argv, env in seen:
        assert argv[:6] == ["mise", "--cd", str(estate.ROOT), "exec", "--", "terraform"]
        assert env["MISE_TRUSTED_CONFIG_PATHS"] == str(estate.ROOT)


@pytest.mark.parametrize("explicit", [False, True])
def test_global_scopes_runner_definitions_to_configured_repositories(
    tmp_path, monkeypatch, explicit
):
    """Global IAM follows estate runner repositories rather than arbitrary images."""
    estate = _load()
    account = "076463784618"
    root = tmp_path / account
    root.mkdir()
    repository = "us-east1-docker.pkg.dev/project/ge/aws-runner"
    (root / "configuration.json").write_text(
        json.dumps(
            {
                "regions": [
                    {
                        "region": "us-east-2",
                        "runner_image": repository + "@sha256:" + "a" * 64,
                    }
                ]
            }
        )
    )
    argv = ["estate", "global", "--plan-only"]
    if explicit:
        argv += ["--runner-image", repository + "-new@sha256:" + "b" * 64]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr(estate, "ESTATES", tmp_path)
    monkeypatch.setattr(
        estate.boto3,
        "Session",
        lambda **kwargs: SimpleNamespace(
            client=lambda name: SimpleNamespace(
                get_caller_identity=lambda: {"Account": account}
            )
        ),
    )
    calls = []
    monkeypatch.setattr(
        estate, "bootstrap_global", lambda *args, **kwargs: calls.append(kwargs)
    )
    estate.main()
    expected = [repository, repository + "-new"] if explicit else [repository]
    assert calls[0]["runner_image_repositories"] == expected


def test_documented_fresh_global_setup_grants_the_planned_runner_repository(
    tmp_path, monkeypatch
):
    """The documented first global command grants registration before regions exist."""
    import shlex

    estate = _load()
    account = "076463784618"
    document = (SCRIPT.parents[1] / "docs/implementation/aws-batch.md").read_text()
    commands = document.replace("\\\n", " ").splitlines()
    command = next(
        line
        for line in commands
        if line.startswith("uv run python scripts/aws_batch_estate.py global")
    )
    command = command.replace("<project>", "project").replace("…", "a" * 64)
    argv = shlex.split(command, comments=True)
    monkeypatch.setattr("sys.argv", ["estate", *argv[4:]])
    monkeypatch.setattr(estate, "ESTATES", tmp_path)
    monkeypatch.setattr(
        estate.boto3,
        "Session",
        lambda **kwargs: SimpleNamespace(
            client=lambda name: SimpleNamespace(
                get_caller_identity=lambda: {"Account": account}
            )
        ),
    )
    calls = []
    monkeypatch.setattr(
        estate, "bootstrap_global", lambda *args, **kwargs: calls.append(kwargs)
    )
    assert not (tmp_path / account / "configuration.json").exists()
    estate.main()
    assert calls[0]["runner_image_repositories"] == [
        "us-east1-docker.pkg.dev/project/ge/aws-batch-runner"
    ]
    assert calls[0]["plan_only"] is False
