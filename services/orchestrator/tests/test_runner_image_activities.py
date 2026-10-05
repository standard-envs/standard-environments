"""Runner publication inspection fences tag races and registry faults."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core.runner_contract import (
    BOOTSTRAP_LABEL,
    HARBOR_COMMIT_LABEL,
    RECIPE_LABEL,
    REQUIREMENTS_LABEL,
    image_contract_digest,
)
from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import (
    publication_authority,
    sign_publication,
    verify_publication,
)
from ge_orchestrator import runner_image_activities as module


@pytest.fixture(autouse=True)
def configured_runner_destination(monkeypatch):
    """The builder's configured repository matches the production-shaped fixtures."""
    settings = module.get_settings()
    configured = settings.model_copy(
        update={
            "gcpbatch": settings.gcpbatch.model_copy(
                update={"runner_image": "registry.test/ge/runner:main"}
            ),
        }
    )
    monkeypatch.setattr(module, "get_settings", lambda: configured)
    from datetime import UTC, datetime

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core.runner_build_admission import authorize_request

    admission_key = Ed25519PrivateKey.generate()
    request_type = RunnerImageRequest

    def authorized_request(*args, **kwargs):
        """Exercise existing build tests with evaluator-authorized requests."""
        return authorize_request(
            request_type(*args, **kwargs),
            admission_key,
            expires_at=int(datetime.now(UTC).timestamp()) + 3600,
        )

    monkeypatch.setitem(globals(), "RunnerImageRequest", authorized_request)
    monkeypatch.setattr(
        "ge_core.runner_build_admission.admission_public_key",
        lambda: admission_key.public_key(),
    )


async def test_reuse_inspects_the_resolved_digest_not_the_mutable_tag(
    monkeypatch,
) -> None:
    """A tag changing between registry reads cannot substitute unverified bytes."""
    labels = {
        HARBOR_COMMIT_LABEL: "a" * 40,
        REQUIREMENTS_LABEL: "b" * 16,
        BOOTSTRAP_LABEL: "c" * 16,
        RECIPE_LABEL: "d" * 16,
    }
    contract = image_contract_digest(labels)
    assert contract is not None
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", contract, "e" * 40
    )
    calls: list[list[str]] = []

    async def command(argv, **kwargs):
        """Return the tag's manifest first and its immutable config second."""
        calls.append(argv)
        if len(calls) == 1:
            return 0, json.dumps({"digest": "sha256:" + "f" * 64}), ""
        return (
            0,
            json.dumps(
                {
                    "architecture": "amd64",
                    "os": "linux",
                    "config": {
                        "Labels": labels,
                        "Entrypoint": [
                            "python",
                            "/opt/ge/runner_bootstrap.py",
                            "ge_core.gcp_batch.runner",
                        ],
                    },
                }
            ),
            "",
        )

    monkeypatch.setattr(module, "command", command)
    result = await module.RunnerImageActivities()._inspect(
        request, request.tag, Path.cwd(), {}
    )
    assert result == request.repository + "@sha256:" + "f" * 64
    assert calls[1][4] == result


async def test_runner_docker_target_never_inherits_catalog_configuration(
    monkeypatch, tmp_path
):
    """Trusted builds use their own daemon or the dedicated host's local daemon."""
    from unittest.mock import AsyncMock

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("DOCKER_HOST", "ssh://inherited-catalog-host")
    monkeypatch.setenv("DOCKER_CONTEXT", "catalog-context")
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(module, "public_key", lambda: key.public_key())
    monkeypatch.setattr(module.activity, "heartbeat", lambda *_: None)
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(key.public_key()),
    )
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    receipt = sign_publication(request, request.repository + "@sha256:" + "c" * 64, key)
    seen = []

    async def inspect(*args, **kwargs):
        """Capture the selected subprocess environment for signed image reuse."""
        seen.append(args[3])
        return receipt.digest

    activities = module.RunnerImageActivities()
    activities._inspect = inspect
    activities._publications = SimpleNamespace(
        runner_publication=AsyncMock(return_value=receipt)
    )
    assert await activities.prepare(request) == receipt
    assert seen[0]["DOCKER_CONTEXT"] == "default"
    assert seen[0]["DOCKER_HOST"] == "unix:///var/run/docker.sock"


@pytest.mark.parametrize(
    ("error", "missing"),
    [
        ("manifest unknown", True),
        ("HTTP 404", False),
        (
            "ERROR: failed to authorize: failed to fetch anonymous token: "
            "unexpected status from GET request to "
            "https://registry.test/token?scope=repository:ge/runner:pull: "
            "404 Not Found",
            False,
        ),
        ("ERROR: registry.test/ge/other:missing: not found", False),
        ("connection refused", False),
        ("403 Forbidden", False),
        ("ssh host not found", False),
    ],
)
async def test_only_registry_absence_requests_a_build(
    monkeypatch, error: str, missing: bool
) -> None:
    """Connectivity, permissions and a broken build host cannot imply absence."""

    async def command(*args, **kwargs):
        """A failed metadata lookup has no trusted output."""
        return 1, "", error

    monkeypatch.setattr(module, "command", command)
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    inspect = module.RunnerImageActivities()._inspect(
        request, request.tag, Path.cwd(), {}
    )
    if missing:
        assert await inspect is None
    else:
        with pytest.raises(RuntimeError, match="registry inspection failed"):
            await inspect


async def test_docker_missing_manifest_names_the_exact_reference(monkeypatch) -> None:
    """Buildx reports registry absence as '<reference>: not found'."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )

    async def command(*args, **kwargs):
        """Use the missing-tag diagnostic observed on the real build host."""
        return 1, "", f"ERROR: {request.tag}: not found"

    monkeypatch.setattr(module, "command", command)
    assert (
        await module.RunnerImageActivities()._inspect(
            request, request.tag, Path.cwd(), {}
        )
        is None
    )


@pytest.mark.parametrize(
    "case",
    [
        "reuse",
        "reuse_other_revision",
        "untrusted",
        "invalid_signature",
        "foreign_authority",
        "tampered_receipt",
        "build",
        "probe",
        "foreign",
        "build_failure",
        "global_contention",
        "rolling_allowance",
        "clone",
        "source",
        "unauthorized",
        "approved_main",
        "fetch_failure",
    ],
)
async def test_preparation_build_and_failure_paths_release_the_slot(
    monkeypatch, tmp_path, case
):
    """Preparation reuses or publishes verified bytes and releases its slot."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(module, "public_key", lambda: key.public_key())
    monkeypatch.setattr(module, "signing_key", lambda _: key)
    from types import SimpleNamespace

    from temporalio.exceptions import ApplicationError

    labels = {
        HARBOR_COMMIT_LABEL: "a" * 40,
        REQUIREMENTS_LABEL: "b" * 16,
        BOOTSTRAP_LABEL: "c" * 16,
        RECIPE_LABEL: "d" * 16,
    }
    contract = image_contract_digest(labels)
    assert contract is not None
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        contract,
        "e" * 40,
        publication_authority(key.public_key()),
    )
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    digest = request.repository + "@sha256:" + "f" * 64
    calls = []
    configured = module.get_settings()
    build_root = tmp_path / "writable-build-scratch"
    configured = configured.model_copy(
        update={
            "runner_publication": configured.runner_publication.model_copy(
                update={"build_work_dir": build_root}
            )
        }
    )
    monkeypatch.setattr(module, "get_settings", lambda: configured)
    mkdir = Path.mkdir

    def readonly_release_mkdir(path, *args, **kwargs):
        """The hardened service cannot write build scratch inside its release."""
        if path == tmp_path / ".ge-data" / "runner-builds":
            raise PermissionError("release checkout is read-only")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", readonly_release_mkdir)
    published = case in {
        "reuse",
        "reuse_other_revision",
        "untrusted",
        "invalid_signature",
        "foreign_authority",
        "tampered_receipt",
    }
    trusted = case in {"reuse", "reuse_other_revision"}

    async def command(argv, *, cwd, env):
        """Script commands with the metadata shape the real registry returns."""
        nonlocal published
        calls.append(argv)
        assert env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
        if argv[0] == "scp":
            return 0, "", ""
        if argv[0] == "ssh":
            if "mktemp" in argv[-1]:
                return 0, "/var/cache/ge-runner-builds/ge-source.fixture123", ""
            if "rm -rf" in argv[-1]:
                return 0, "", ""
            if "runner_contract_digest" in argv[-1]:
                return 0, "wrong" if case == "probe" else contract, ""
            if case == "build_failure":
                return 1, "", "build failed"
            published = True
            return (
                0,
                "pushed "
                + (
                    "foreign.test/other@sha256:" + "f" * 64
                    if case == "foreign"
                    else digest
                ),
                "",
            )
        if argv[0] == "docker":
            if not published:
                return 1, "", f"ERROR: {request.tag}: not found"
            if argv[-1] == "{{json .Manifest}}":
                return 0, json.dumps({"digest": "sha256:" + "f" * 64}), ""
            return (
                0,
                json.dumps(
                    {
                        "architecture": "amd64",
                        "os": "linux",
                        "config": {
                            "Labels": labels,
                            "Entrypoint": [
                                "python",
                                "/opt/ge/runner_bootstrap.py",
                                "ge_core.gcp_batch.runner",
                            ],
                        },
                    }
                ),
                "",
            )
        if argv == ["git", "rev-parse", "HEAD"]:
            return (
                0,
                (
                    "b" * 40
                    if case
                    in {
                        "unauthorized",
                        "reuse_other_revision",
                        "approved_main",
                        "fetch_failure",
                    }
                    else request.source_commit
                ),
                "",
            )
        if argv[:2] == ["git", "clone"]:
            assert Path(argv[-1]).is_relative_to(build_root)
            if case == "clone":
                return 1, "", "clone failed"
            Path(argv[-1]).mkdir(parents=True)
            return 0, "", ""
        if argv[:2] == ["git", "remote"]:
            return 0, "https://github.com/internal/repo", ""
        if argv[:2] == ["git", "fetch"]:
            assert cwd.is_relative_to(build_root)
            assert argv[-2:] == [
                "https://github.com/internal/repo",
                "+refs/heads/main:refs/ge/runner-authorized-main",
            ]
            return (1 if case == "fetch_failure" else 0), "", ""
        if argv[:2] == ["git", "merge-base"]:
            assert argv[2:] == [
                "--is-ancestor",
                request.source_commit,
                "refs/ge/runner-authorized-main",
            ]
            return (1 if case == "unauthorized" else 0), "", ""
        if argv[0] == "git":
            return (1 if case == "source" else 0), "", ""
        assert build_root in cwd.parents
        if "-c" in argv:
            return 0, ("wrong" if case == "probe" else contract), ""
        if case == "build_failure":
            return 1, "", "build failed"
        published = True
        return (
            0,
            "pushed "
            + (
                "foreign.test/other@sha256:" + "f" * 64 if case == "foreign" else digest
            ),
            "",
        )

    async def managed_build(request, checkout, env, run):
        """Model managed service results while preserving local authorization and
        inspection."""
        nonlocal published
        calls.append(["managed-build", "scripts/build_batch_runner_image.py"])
        assert env["DOCKER_CONTEXT"] == "default"
        if case == "probe":
            raise ApplicationError("toolchain differs", non_retryable=True)
        if case in {"global_contention", "rolling_allowance"}:
            from test_runner_build_executor import ManagedService

            from ge_core.config import RunnerCloudBuildSettings
            from ge_orchestrator.runner_build_budget import (
                claim_build_budget,
                complete_build_budget,
            )

            service = ManagedService()
            config = RunnerCloudBuildSettings(
                project="runner-project",
                location="us-east1",
                source_bucket="runner-source",
                toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
                service_account="build@runner-project.iam.gserviceaccount.com",
                max_builds_per_day=1,
            )
            await claim_build_budget(service, config, request.repository, "first/1")
            if case == "rolling_allowance":
                await complete_build_budget(service, "first/1")
            try:
                await claim_build_budget(
                    service, config, request.repository, "second/1"
                )
            finally:
                assert len(service.ledger.data["entries"]) == 1
        if case == "build_failure":
            raise RuntimeError("managed build failed")
        published = True
        return "foreign.test/other@sha256:" + "f" * 64 if case == "foreign" else digest

    monkeypatch.setattr(module, "remote_build", managed_build)
    monkeypatch.setattr(module, "command", command)
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(module.activity, "heartbeat", lambda *_: None)
    activities = module.RunnerImageActivities()
    from unittest.mock import AsyncMock

    def retained_receipt(*_):
        """Corrupt stored receipts remain present but cannot authorize reuse."""
        receipt = sign_publication(request, digest, key)
        if trusted:
            return receipt
        if case == "invalid_signature":
            return replace(receipt, signature="invalid")
        if case == "foreign_authority":
            foreign_key = Ed25519PrivateKey.generate()
            foreign_request = replace(
                request, authority=publication_authority(foreign_key.public_key())
            )
            return sign_publication(foreign_request, digest, foreign_key)
        if case == "tampered_receipt":
            return replace(receipt, request=replace(request, source_commit="c" * 40))
        return None

    activities._publications = SimpleNamespace(
        runner_publication=AsyncMock(side_effect=retained_receipt),
        record_runner_publication=AsyncMock(),
    )
    if case in {"probe", "foreign", "source", "unauthorized", "rolling_allowance"}:
        with pytest.raises(ApplicationError) as error:
            await activities.prepare(request)
        assert error.value.non_retryable
    elif case in {"build_failure", "clone", "fetch_failure", "global_contention"}:
        with pytest.raises(RuntimeError):
            await activities.prepare(request)
    else:
        receipt = await activities.prepare(request)
        assert receipt == sign_publication(request, digest, key)
        assert verify_publication(receipt, key.public_key())
    if case == "unauthorized":
        assert any(argv[:2] == ["git", "merge-base"] for argv in calls)
        assert not any(
            argv[0] == "uv" or argv[:2] == ["git", "checkout"] for argv in calls
        )
    assert not activities._lock.locked()
    builds = [
        argv
        for argv in calls
        if any("scripts/build_batch_runner_image.py" in part for part in argv)
    ]
    assert len(builds) == (
        1
        if case
        in {
            "build",
            "probe",
            "untrusted",
            "foreign",
            "build_failure",
            "global_contention",
            "rolling_allowance",
            "approved_main",
            "invalid_signature",
            "foreign_authority",
            "tampered_receipt",
        }
        else 0
    )
    published = True
    trusted = True
    assert await activities.prepare(request) == sign_publication(request, digest, key)
    if case == "reuse_other_revision":
        assert all(argv[0] == "docker" for argv in calls)


async def test_missing_builder_key_refuses_before_executing_source(
    monkeypatch, tmp_path
):
    """A signing configuration error is nonretryable and executes no source."""
    from unittest.mock import AsyncMock

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from temporalio.exceptions import ApplicationError

    from ge_core.runner_publications import RunnerPublicationConfigurationError

    key = Ed25519PrivateKey.generate()
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(key.public_key()),
    )
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(module, "public_key", lambda: key.public_key())
    monkeypatch.setattr(module.activity, "heartbeat", lambda *_: None)

    def missing_signer(_):
        """The build worker alone must hold the matching private signing key."""
        raise RunnerPublicationConfigurationError(
            "runner publication configuration: SIGNING_KEY_FILE is unset"
        )

    monkeypatch.setattr(module, "signing_key", missing_signer)
    command = AsyncMock()
    monkeypatch.setattr(module, "command", command)
    activities = module.RunnerImageActivities()
    activities._inspect = AsyncMock(return_value=None)
    with pytest.raises(ApplicationError, match="SIGNING_KEY_FILE") as error:
        await activities.prepare(request)
    assert error.value.non_retryable
    command.assert_not_awaited()
    assert not activities._lock.locked()


@pytest.mark.parametrize(
    "case",
    [
        "foreign",
        "workflow_id",
        "missing_gcp",
    ],
)
async def test_builder_refuses_unauthorized_destination_before_inspection(
    monkeypatch, tmp_path, case
):
    """Namespace clients cannot choose a build destination or workflow identity."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from temporalio.exceptions import ApplicationError

    key = Ed25519PrivateKey.generate()
    configured = "registry.test/ge/runner"
    provider = "gcpbatch"
    repository = "attacker.test/private/toolchain" if case == "foreign" else configured
    request = RunnerImageRequest(
        provider,
        repository,
        "a" * 16,
        "b" * 40,
        publication_authority(key.public_key()),
    )
    temporal = module.get_settings().temporal
    settings = SimpleNamespace(
        temporal=temporal,
        gcpbatch=SimpleNamespace(
            runner_image=None if case == "missing_gcp" else configured + ":main"
        ),
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(module, "public_key", lambda: key.public_key())
    monkeypatch.setattr(module.activity, "heartbeat", lambda *_: None)
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(
            workflow_id="unrelated-workflow"
            if case == "workflow_id"
            else request.workflow_id
        ),
    )
    activities = module.RunnerImageActivities()
    activities._inspect = AsyncMock(side_effect=AssertionError("inspection reached"))
    command = AsyncMock()
    monkeypatch.setattr(module, "command", command)
    with pytest.raises(
        ApplicationError, match="runner build (destination|workflow)"
    ) as error:
        await activities.prepare(request)
    assert error.value.non_retryable
    activities._inspect.assert_not_awaited()
    command.assert_not_awaited()
    assert not activities._lock.locked()


async def test_authorized_build_reuses_signed_publication_after_code_only_rollout(
    monkeypatch, tmp_path
):
    """An authorized workflow reuses the signed contract image from older source."""
    from unittest.mock import AsyncMock

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    provider = "gcpbatch"
    repository = "registry.test/ge/" + provider
    request = RunnerImageRequest(
        provider,
        repository,
        "a" * 16,
        "b" * 40,
        publication_authority(key.public_key()),
    )
    prior_request = RunnerImageRequest(
        provider,
        repository,
        request.contract,
        "c" * 40,
        request.authority,
    )
    digest = repository + "@sha256:" + "d" * 64
    receipt = sign_publication(prior_request, digest, key)
    temporal = module.get_settings().temporal
    settings = SimpleNamespace(
        temporal=temporal,
        runner_publication=module.get_settings().runner_publication,
        gcpbatch=SimpleNamespace(runner_image=repository + ":main"),
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(module, "public_key", lambda: key.public_key())
    monkeypatch.setattr(module.activity, "heartbeat", lambda *_: None)
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    command = AsyncMock()
    monkeypatch.setattr(module, "command", command)
    activities = module.RunnerImageActivities()
    activities._inspect = AsyncMock(return_value=digest)
    activities._publications = SimpleNamespace(
        runner_publication=AsyncMock(return_value=receipt),
    )
    assert await activities.prepare(request) == receipt
    command.assert_not_awaited()
    assert not activities._lock.locked()


async def test_foreign_request_authority_refuses_before_inspection(
    monkeypatch, tmp_path
):
    """A valid workflow identity cannot override the builder's verification key."""
    from unittest.mock import AsyncMock

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from temporalio.exceptions import ApplicationError

    key = Ed25519PrivateKey.generate()
    foreign_key = Ed25519PrivateKey.generate()
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(foreign_key.public_key()),
    )
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(module, "public_key", lambda: key.public_key())
    monkeypatch.setattr(module.activity, "heartbeat", lambda *_: None)
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    activities = module.RunnerImageActivities()
    activities._inspect = AsyncMock(side_effect=AssertionError("inspection reached"))
    command = AsyncMock()
    monkeypatch.setattr(module, "command", command)
    with pytest.raises(ApplicationError, match="another authority") as error:
        await activities.prepare(request)
    assert error.value.non_retryable
    activities._inspect.assert_not_awaited()
    command.assert_not_awaited()
    assert not activities._lock.locked()


@pytest.mark.parametrize(
    "case",
    ["deployed", "merged_main", "merged_ancestor", "unmerged", "unknown", "outage"],
)
async def test_source_authorization_uses_real_trusted_main_without_mutating_release(
    monkeypatch, tmp_path, case
):
    """Only deployed or merged commits authorize a detached disposable checkout."""
    import os
    import subprocess

    from temporalio.exceptions import ApplicationError

    upstream = tmp_path / "upstream"
    release = tmp_path / "release"
    checkout = tmp_path / "scratch"
    upstream.mkdir()

    def git(cwd, *args):
        """Build local repository history without user hooks or network access."""
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=Runner Test",
                "-c",
                "user.email=runner@test.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git(upstream, "init", "--quiet", "--initial-branch=main")
    (upstream / "source").write_text("deployed")
    git(upstream, "add", "source")
    git(upstream, "commit", "--quiet", "-m", "deployed")
    deployed = git(upstream, "rev-parse", "HEAD")
    git(tmp_path, "clone", "--quiet", str(upstream), str(release))
    (upstream / "source").write_text("merged ancestor")
    git(upstream, "commit", "--quiet", "-am", "merged ancestor")
    ancestor = git(upstream, "rev-parse", "HEAD")
    (upstream / "source").write_text("merged main")
    git(upstream, "commit", "--quiet", "-am", "merged main")
    merged = git(upstream, "rev-parse", "HEAD")
    git(release, "checkout", "--quiet", "-b", "unmerged")
    (release / "source").write_text("unmerged request code")
    git(release, "commit", "--quiet", "-am", "unmerged")
    unmerged = git(release, "rev-parse", "HEAD")
    git(release, "checkout", "--quiet", "main")
    if case == "outage":
        git(release, "remote", "set-url", "origin", str(tmp_path / "unavailable"))
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        {
            "deployed": deployed,
            "merged_main": merged,
            "merged_ancestor": ancestor,
            "unmerged": unmerged,
            "unknown": "f" * 40,
            "outage": merged,
        }[case],
    )
    monkeypatch.setattr(module.activity, "heartbeat", lambda *_: None)
    activities = module.RunnerImageActivities()
    if case in {"unmerged", "unknown"}:
        with pytest.raises(
            ApplicationError, match="neither deployed nor merged"
        ) as error:
            await activities._checkout_source(
                request, release, checkout, dict(os.environ)
            )
        assert error.value.non_retryable
        assert not (checkout / "source").exists()
    elif case == "outage":
        with pytest.raises(RuntimeError, match="trusted main fetch failed"):
            await activities._checkout_source(
                request, release, checkout, dict(os.environ)
            )
        assert not (checkout / "source").exists()
    else:
        await activities._checkout_source(request, release, checkout, dict(os.environ))
        assert git(checkout, "rev-parse", "HEAD") == request.source_commit
    assert git(release, "rev-parse", "HEAD") == deployed
    assert (release / "source").read_text() == "deployed"
    assert not (release / ".git" / "refs" / "ge").exists()


@pytest.mark.parametrize("impersonate", [False, True])
async def test_private_registry_inspections_refresh_controller_auth(
    monkeypatch, tmp_path, impersonate
):
    """Private tag and digest inspections get fresh controller-only credentials."""
    import base64
    import stat
    from unittest.mock import Mock

    import google.auth

    labels = {
        HARBOR_COMMIT_LABEL: "a" * 40,
        REQUIREMENTS_LABEL: "b" * 16,
        BOOTSTRAP_LABEL: "c" * 16,
        RECIPE_LABEL: "d" * 16,
    }
    contract = image_contract_digest(labels)
    assert contract is not None
    request = RunnerImageRequest(
        "gcpbatch", "us-east1-docker.pkg.dev/proj/runners/runner", contract, "b" * 40
    )
    credentials = SimpleNamespace(token=None)
    tokens = iter(["first-read-token", "second-read-token"])

    def refresh(transport):
        """Rotate the fake ADC token between pre-build and post-build inspection."""
        credentials.token = next(tokens)

    credentials.refresh = Mock(side_effect=refresh)
    default = Mock(return_value=(credentials, "proj"))
    monkeypatch.setattr(google.auth, "default", default)
    target = "ge-runner-controller@project-test.iam.gserviceaccount.com"
    impersonation = Mock(return_value=credentials)
    monkeypatch.setattr(
        "ge_orchestrator.runner_cloud_build.worker_credentials", impersonation
    )
    if impersonate:
        from ge_core.config import RunnerCloudBuildSettings

        settings = module.get_settings()
        config = RunnerCloudBuildSettings(
            project="project-test",
            location="us-east1",
            source_bucket="source-test",
            toolchain_image="registry.test/toolchain@sha256:" + "a" * 64,
            service_account="builder@project-test.iam.gserviceaccount.com",
            controller_service_account=target,
        )
        monkeypatch.setattr(
            module,
            "get_settings",
            lambda: settings.model_copy(
                update={
                    "runner_publication": settings.runner_publication.model_copy(
                        update={"cloud_build": config}
                    )
                }
            ),
        )
    docker_config = tmp_path / "state" / "docker"
    env = {"DOCKER_CONFIG": str(docker_config), "DOCKER_CONTEXT": "default"}
    seen = []

    async def command(argv, *, env, **kwargs):
        """Model a private registry that refuses anonymous Docker requests."""
        config_path = Path(env["DOCKER_CONFIG"]) / "config.json"
        if not config_path.is_file():
            return 1, "", "401 Unauthorized"
        config = json.loads(config_path.read_text())
        assert set(config) == {"auths"}
        assert set(config["auths"]) == {"us-east1-docker.pkg.dev"}
        credential = base64.b64decode(
            config["auths"]["us-east1-docker.pkg.dev"]["auth"]
        ).decode()
        assert credential.startswith("oauth2accesstoken:")
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(config_path.parent.stat().st_mode) == 0o700
        seen.append((config_path, credential))
        if argv[-1] == "{{json .Manifest}}":
            return 0, json.dumps({"digest": "sha256:" + "c" * 64}), ""
        return (
            0,
            json.dumps(
                {
                    "architecture": "amd64",
                    "os": "linux",
                    "config": {
                        "Labels": labels,
                        "Entrypoint": [
                            "python",
                            "/opt/ge/runner_bootstrap.py",
                            "ge_core.gcp_batch.runner",
                        ],
                    },
                }
            ),
            "",
        )

    monkeypatch.setattr(module, "command", command)
    activities = module.RunnerImageActivities()
    digest = request.repository + "@sha256:" + "c" * 64
    assert await activities._inspect(request, request.tag, tmp_path, env) == digest
    assert await activities._inspect(request, digest, tmp_path, env) == digest
    assert [credential for _, credential in seen] == [
        "oauth2accesstoken:first-read-token",
        "oauth2accesstoken:first-read-token",
        "oauth2accesstoken:second-read-token",
        "oauth2accesstoken:second-read-token",
    ]
    assert all(not path.exists() for path, _ in seen)
    assert credentials.refresh.call_count == 2
    if impersonate:
        default.assert_not_called()
        assert impersonation.call_count == 2
        impersonation.assert_called_with(target)
    else:
        default.assert_called_with(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        impersonation.assert_not_called()
    assert env["DOCKER_CONFIG"] == str(docker_config)


@pytest.mark.parametrize("token", [None, ""])
async def test_private_registry_inspection_refuses_missing_adc_token(
    monkeypatch, tmp_path, token
):
    """Missing ADC authentication never becomes anonymous registry inspection."""
    from unittest.mock import AsyncMock, Mock

    import google.auth

    credentials = SimpleNamespace(token=token, refresh=Mock())
    monkeypatch.setattr(
        google.auth, "default", Mock(return_value=(credentials, "proj"))
    )
    command = AsyncMock(return_value=(1, "", "401 Unauthorized"))
    monkeypatch.setattr(module, "command", command)
    request = RunnerImageRequest(
        "gcpbatch", "us-east1-docker.pkg.dev/proj/runners/runner", "a" * 16, "b" * 40
    )
    with pytest.raises(RuntimeError, match="registry authentication"):
        await module.RunnerImageActivities()._inspect(
            request, request.tag, tmp_path, {"DOCKER_CONFIG": str(tmp_path / "docker")}
        )
    command.assert_not_awaited()
