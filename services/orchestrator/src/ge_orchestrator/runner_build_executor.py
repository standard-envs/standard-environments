"""Source-selected code runs only on a fresh managed Cloud Build worker."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import shlex
import tarfile
import time
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_cli_core.harbor.pin import HarborPin
from ge_core.config import RunnerCloudBuildSettings, get_settings
from ge_core.file_digest import sha256_file
from ge_core.runner_build_admission import verify_build_admission
from ge_core.runner_contract import (
    MANAGED_UV_PROJECT_ENVIRONMENT,
    MANAGED_UV_PYTHON_ARGUMENTS,
    repo_root,
    validate_recipe_configuration,
)
from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import RunnerPublicationConfigurationError

from .runner_build_budget import claim_build_budget, complete_build_budget
from .runner_build_events import build_events, provider_topic
from .runner_build_identity import TERMINAL, build_tag
from .runner_build_identity import matches as _matches
from .runner_cloud_build import (
    BuildIntent,
    BuildIntentConflict,
    BuildRejected,
    GoogleCloudBuild,
)

HEARTBEAT_SECONDS = 5
RECONCILE_SECONDS = 60
FINAL_SNAPSHOT_SECONDS = 10
CLEANUP_RESERVE_SECONDS = 210


def cloud_build_settings() -> RunnerCloudBuildSettings:
    """Refuse the legacy persistent execution route before selected source runs."""
    config = get_settings().runner_publication.cloud_build
    if config is None:
        raise RunnerPublicationConfigurationError(
            "runner publication configuration: managed Cloud Build sett"
            "ings are required"
        )
    return config


def harbor_pin(checkout: Path) -> HarborPin:
    """Read only static pin data; controller credentials access the deployed
    fork URL."""
    root = repo_root()
    if root is None:
        raise RuntimeError("runner controller has no deployed source checkout")
    pins = []
    for tree in (root, checkout):
        path = tree / "packages/ge-core/pyproject.toml"
        if not path.resolve().is_relative_to(tree.resolve()):
            raise RunnerPublicationConfigurationError(
                "runner Harbor pin leaves its checkout"
            )
        data = tomllib.loads(path.read_text())
        spec = next(
            (
                value
                for value in data["project"]["dependencies"]
                if value.split("@", 1)[0].split("[", 1)[0].strip() == "harbor"
            ),
            "",
        )
        pin = HarborPin.parse(spec, distribution="harbor")
        companion = next(
            (
                value
                for value in data["project"]["dependencies"]
                if value.split("@", 1)[0].strip() == "harbor-rewardkit"
            ),
            "",
        )
        rewardkit = HarborPin.parse(companion, distribution="harbor-rewardkit")
        if (pin.url, pin.commit) != (rewardkit.url, rewardkit.commit):
            raise RunnerPublicationConfigurationError(
                "runner Harbor companion pin differs"
            )
        pins.append(pin)
    deployed, selected = pins
    if selected.kind != "git" or selected.url != deployed.url or not selected.commit:
        raise RunnerPublicationConfigurationError(
            "runner Harbor pin must use the deployed fork URL"
        )
    if not re.fullmatch(r"[0-9a-f]{40}", selected.commit):
        raise RunnerPublicationConfigurationError(
            "runner Harbor source must be fully pinned"
        )
    return selected


async def source_archive(
    checkout: Path,
    env: dict[str, str],
    run: Callable[..., Awaitable[tuple[int, str, str]]],
    pin: HarborPin,
) -> Path:
    """Snapshot authorized Git objects without controller configuration or
    credentials."""
    bundle = checkout.parent / "source.bundle"
    fork = checkout.parent / "harbor"
    harbor_bundle = checkout.parent / "harbor.bundle"
    commands = [
        (["git", "bundle", "create", str(bundle), "HEAD"], checkout),
        (
            ["git", "clone", "--quiet", "--no-checkout", str(pin.url), str(fork)],
            checkout,
        ),
        (["git", "fetch", "--quiet", "origin", str(pin.commit)], fork),
        (["git", "checkout", "--quiet", "--detach", str(pin.commit)], fork),
        (["git", "rev-parse", "HEAD"], fork),
        (["git", "bundle", "create", str(harbor_bundle), "HEAD"], fork),
    ]
    for argv, cwd in commands:
        code, stdout, _ = await run(argv, cwd=cwd, env=env)
        if code or (argv[1] == "rev-parse" and stdout.strip() != pin.commit):
            raise RuntimeError("authorized runner source bundle failed")
    archive = checkout.parent / "source.tar.gz"
    with (
        archive.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as tar,
    ):
        for path in (bundle, harbor_bundle):
            member = tarfile.TarInfo(path.name)
            member.size, member.mode = path.stat().st_size, 0o600
            with path.open("rb") as handle:
                tar.addfile(member, handle)
    return archive


def recipe_registry_hosts(checkout: Path) -> list[str]:
    """Derive private Artifact Registry base hosts from the authorized pinned recipe."""
    path = checkout / "images/batch-runner/Dockerfile"
    if not path.resolve().is_relative_to(checkout.resolve()):
        raise RunnerPublicationConfigurationError("runner recipe leaves its checkout")
    hosts = set()
    for line in path.read_text().splitlines():
        if not line.lstrip().upper().startswith("FROM "):
            continue
        words = shlex.split(line, comments=True)
        if not words or words[0].upper() != "FROM":
            continue
        reference = words[2] if words[1].startswith("--platform=") else words[1]
        host = reference.split("/", 1)[0]
        if not (urlsplit("//" + host).hostname or "").endswith("-docker.pkg.dev"):
            continue
        if not re.fullmatch(
            r"[a-z0-9-]+-docker\.pkg\.dev(?::[0-9]+)?/[A-Za-z0-9._/-]+@sha256:[0-9a-f]{64}",
            reference,
        ):
            raise RunnerPublicationConfigurationError(
                "runner private base must be pinned"
            )
        hosts.add(host)
    return sorted(hosts)


def build_config(
    request: RunnerImageRequest,
    config: RunnerCloudBuildSettings,
    pin: HarborPin,
    remaining_seconds: int,
    *,
    checkout: Path | None = None,
) -> dict[str, Any]:
    """Generate every orchestration instruction from deployed code and
    trusted settings."""
    registry, repository = request.repository.rsplit("/", 1)
    queue = min(config.queue_seconds, max(1, remaining_seconds // 4))
    timeout = min(config.timeout_seconds, remaining_seconds - queue - 60)
    if timeout < 1:
        raise RuntimeError("runner build has no remaining execution budget")
    probe = (
        "from ge_core.runner_contract import runner_contract_digest"
        "; print(runner_contract_digest())"
    )
    recipe_root = checkout or repo_root()
    if recipe_root is None:
        raise RunnerPublicationConfigurationError("runner build recipe is unavailable")
    validate_recipe_configuration(recipe_root)
    registries = sorted({registry.split("/")[0], *recipe_registry_hosts(recipe_root)})
    auth = shlex.join(
        [
            "python",
            "-I",
            "/opt/ge/bootstrap_registry_auth.py",
            *[argument for host in registries for argument in ("--registry", host)],
            "--directory",
            "/workspace/docker-config",
            "--minimum-lifetime",
            str(timeout),
        ]
    )
    # Frozen sync fetches hash-locked artifact URLs without index resolution.
    # The backend wheelhouse does not need the runtime closure: managed build
    # 62af936c-c001-4e59-9dfc-14ce46aa031b installed 117 packages with this command.
    managed_uv = ["/usr/local/bin/uv", "run", *MANAGED_UV_PYTHON_ARGUMENTS]
    setup = (
        "set -eu; umask 077; cd /workspace; "
        "mkdir -m 700 build-home tmp uv-cache docker-config; " + auth + "; "
        "git clone --quiet --mirror harbor.bundle harbor.git; "
        "git config --global url.file:///workspace/harbor.git.insteadOf "
        + shlex.quote(str(pin.url))
        + "; "
        "git clone --quiet source.bundle source; cd /workspace/source; "
        "git checkout --quiet --detach "
        + shlex.quote(request.source_commit)
        + '; test "$(git rev-parse HEAD)" = '
        + shlex.quote(request.source_commit)
        + "; "
        + shlex.join(managed_uv)
        + " --frozen --package ge-core --no-dev "
        "--no-index --find-links /opt/ge/build-backend-wheels python -c "
        + shlex.quote(probe)
        + " > /workspace/probe-contract"
    )
    verify = (
        (
            "import pathlib,sys; actual=pathlib.Path('/workspace/probe-"
            "contract').read_text().strip(); "
        )
        + "sys.exit(0 if actual == "
        + repr(request.contract)
        + " else 42)"
    )
    build = "set -eu; cd /workspace/source; exec " + shlex.join(
        [
            *managed_uv,
            "--frozen",
            "--package",
            "ge-core",
            "--no-dev",
            "--no-index",
            "--find-links",
            "/opt/ge/build-backend-wheels",
            "python",
            "scripts/build_batch_runner_image.py",
            "--registry",
            registry,
            "--repository",
            repository,
            "--provider",
            request.provider,
            "--image-version",
            request.tag.rsplit(":", 1)[1],
            "--no-push",
        ]
    )
    environment = [
        "HOME=/workspace/build-home",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "TMPDIR=/workspace/tmp",
        "UV_CACHE_DIR=/workspace/uv-cache",
        "UV_PROJECT_ENVIRONMENT=" + MANAGED_UV_PROJECT_ENVIRONMENT,
        "GE_RUNNER_BUILD_BACKENDS=/opt/ge/build-backend-wheels",
        "DOCKER_CONFIG=/workspace/docker-config",
        "DOCKER_CONTEXT=default",
        "DOCKER_HOST=unix:///var/run/docker.sock",
        "PYTHONPATH=",
        "GIT_TERMINAL_PROMPT=0",
    ]
    steps = []
    for name, script in [
        ("probe-contract", setup),
        ("verify-contract", "python -I -c " + shlex.quote(verify)),
        ("build-runner", build),
    ]:
        steps.append(
            {
                "id": name,
                "name": config.toolchain_image,
                "entrypoint": "sh",
                "args": ["-ceu", script.replace("$", "$$")],
                "env": environment,
            }
        )
    return {
        "steps": steps,
        "images": [request.tag],
        (
            "serviceAccount"
        ): f"projects/{config.project}/serviceAccounts/{config.service_account}",
        "options": {
            "logging": "CLOUD_LOGGING_ONLY",
            "pubsubTopic": provider_topic(config),
        },
        "timeout": f"{timeout}s",
        "queueTtl": f"{queue}s",
    }


async def _call(operation: Awaitable[Any], checkpoint: dict[str, Any]) -> Any:
    """Keep transport operations alive without losing the accepted build checkpoint."""
    task: asyncio.Future[Any] = asyncio.ensure_future(operation)
    try:
        for _ in range(12):
            activity.heartbeat(checkpoint)
            if await asyncio.wait({task}, timeout=HEARTBEAT_SECONDS) == ({task}, set()):
                return await task
        raise RuntimeError("runner controller transport exceeded its operation bound")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _recover(
    client: Any,
    data: dict[str, Any],
    *,
    seconds: float | None = None,
    initial_snapshot: bool = False,
) -> dict[str, Any]:
    """An uncertain create acknowledgement never authorizes another immediate POST."""
    if seconds is None:
        seconds = RECONCILE_SECONDS
    found: dict[str, Any] | None = None

    async def snapshot() -> bool:
        """Adopt only an exact provider build; an unchanged lookup keeps waiting."""
        nonlocal found
        builds = await _call(client.find(data["tag"]), data)
        matches = [build for build in builds if _matches(build, data["config"])]
        if len(matches) > 1:
            for build in matches:
                await _call(client.cancel(build["id"]), data)
            raise RuntimeError("multiple accepted runner builds were found")
        if matches:
            found = matches[0]
        return found is not None

    if initial_snapshot and await snapshot():
        assert found is not None
        return found
    try:
        await _wait_for_event(
            build_events.wait_until(data["tag"], snapshot), data, seconds
        )
    except TimeoutError:
        # A deadline snapshot preserves adoption when a provider notification was lost.
        if not await snapshot():
            raise RuntimeError(
                "runner build submission remains uncertain; refusing duplicate POST"
            ) from None
    assert found is not None
    return found


async def _wait_for_event(
    operation: Awaitable[None], checkpoint: dict[str, Any], seconds: float
) -> None:
    """Heartbeat an idle event wait without reading provider or storage state."""
    task = asyncio.ensure_future(operation)
    try:
        async with asyncio.timeout(max(0, seconds)):
            while not task.done():
                activity.heartbeat(checkpoint)
                await asyncio.wait({task}, timeout=HEARTBEAT_SECONDS)
            await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _abandon_pre_submission(
    client: Any,
    name: str,
    permit: str,
    checkpoint: dict[str, Any],
    previous_generation: int,
    owned_submission_generation: int | None,
) -> bool:
    """Fence unsubmitted intent writers before releasing the charged global slot."""
    current = await client.load_intent(name)
    if current is not None:
        data = current.data
        if data.get("config_digest") != checkpoint["config_digest"]:
            return False
        if data.get("sequence") == checkpoint["sequence"]:
            if data.get("phase") == "preparation-failed":
                await complete_build_budget(client, permit)
                return True
            if data.get("phase") != "ready" and not (
                data.get("phase") == "submitting"
                and current.generation == owned_submission_generation
            ):
                return False
        elif current.generation != previous_generation or data.get("terminal") in {
            None,
            "SUCCESS",
        }:
            return False
    elif previous_generation:
        return False
    try:
        await client.save_intent(
            name,
            {
                **checkpoint,
                "phase": "preparation-failed",
                "terminal": "PREPARATION_FAILED",
            },
            current.generation if current else 0,
        )
    except BuildIntentConflict:
        return False
    await complete_build_budget(client, permit)
    return True


def config_digest(
    request: RunnerImageRequest,
    config: RunnerCloudBuildSettings,
    pin: HarborPin,
    checkout: Path,
) -> str:
    """Hash the build at its full budget so the time left never changes it."""
    # Review note: an intent stored by the old clock-bound digest fails its retry once
    # here, as it already did before (each retry had less time, so another digest).
    # That window is one deploy; the next workflow run keys a new intent name.
    full = 4 * (config.timeout_seconds + config.queue_seconds + 60)
    template = build_config(request, config, pin, full, checkout=checkout)
    identity = {k: v for k, v in template.items() if k not in {"timeout", "queueTtl"}}
    identity["options"] = {
        k: v for k, v in template["options"].items() if k != "pubsubTopic"
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


async def remote_build(
    request: RunnerImageRequest,
    checkout: Path,
    env: dict[str, str],
    run: Callable[..., Awaitable[tuple[int, str, str]]],
    *,
    client: Any = None,
) -> str:
    """Submit or rejoin one fresh managed worker; never execute source on the
    controller."""
    verify_build_admission(request)
    config = cloud_build_settings()
    info = activity.info()
    if (
        not info.workflow_id
        or not info.workflow_run_id
        or info.start_to_close_timeout is None
        or info.schedule_to_close_timeout is None
    ):
        raise RunnerPublicationConfigurationError(
            "managed runner build requires workflow identity and bounded deadlines"
        )
    identity = "\0".join([info.workflow_id, info.workflow_run_id, info.activity_id])
    invocation = hashlib.sha256(identity.encode()).hexdigest()[:32]
    name = f"runner-builds/{invocation}/intent.json"
    pin = harbor_pin(checkout)
    deadline = (
        min(
            info.started_time.timestamp() + info.start_to_close_timeout.total_seconds(),
            info.scheduled_time.timestamp()
            + info.schedule_to_close_timeout.total_seconds(),
        )
        - CLEANUP_RESERVE_SECONDS
    )
    template = build_config(
        request, config, pin, int(deadline - time.time()), checkout=checkout
    )
    digest = config_digest(request, config, pin, checkout)
    own_client = client is None
    if own_client:
        client = await _call(
            asyncio.to_thread(GoogleCloudBuild, config), {"invocation": invocation}
        )
    intent: BuildIntent | None = None
    permit: str | None = None
    preparation: dict[str, Any] | None = None
    previous_generation = 0
    owned_submission_generation: int | None = None
    submission_attempted = False
    registered_tag: str | None = None
    try:
        intent = await _call(client.load_intent(name), {"invocation": invocation})
        if intent is not None and intent.data["config_digest"] != digest:
            raise RunnerPublicationConfigurationError(
                "runner build intent has different trusted configuration"
            )
        if intent is None or (
            intent.data.get("terminal") not in {None, "SUCCESS"}
            and info.attempt > intent.data["activity_attempt"]
        ):
            sequence = 1 if intent is None else intent.data["sequence"] + 1
            permit = f"{invocation}/{sequence}"
            previous_generation = intent.generation if intent else 0
            preparation = {
                "project": config.project,
                "location": config.location,
                "sequence": sequence,
                "activity_attempt": info.attempt,
                "config_digest": digest,
            }
            await _call(
                claim_build_budget(client, config, request.repository, permit),
                {"invocation": invocation},
            )
            archive = await source_archive(checkout, env, run, pin)
            source_hash, _ = await asyncio.to_thread(sha256_file, archive)
            source_name = f"runner-builds/{invocation}/{sequence}/{source_hash}.tar.gz"
            generation = await _call(
                client.upload_source(source_name, archive), {"invocation": invocation}
            )
            tag = build_tag(invocation, sequence)
            complete = {
                **template,
                "tags": [tag, "ge-config-" + digest[:32]],
                "source": {
                    "storageSource": {
                        "bucket": config.source_bucket,
                        "object": source_name,
                        "generation": generation,
                    }
                },
            }
            data = {
                "phase": "ready",
                "project": config.project,
                "location": config.location,
                "sequence": sequence,
                "activity_attempt": info.attempt,
                "config_digest": digest,
                "tag": tag,
                "config": complete,
                "source_name": source_name,
                "source_generation": generation,
            }
            intent = await _call(
                client.save_intent(name, data, intent.generation if intent else 0), data
            )
        data = intent.data
        if "config" in data:
            topic = data["config"].get("options", {}).get("pubsubTopic")
            if (
                not isinstance(topic, str)
                or re.fullmatch(
                    re.escape(
                        f"projects/{config.project}/topics/{config.events_subscription_prefix}-"
                    )
                    + r"[A-Za-z0-9._~%+-]+",
                    topic,
                )
                is None
            ):
                raise RunnerPublicationConfigurationError(
                    "runner build intent has invalid notification routing"
                )
        if data["phase"] == "preparation-failed":
            raise RuntimeError("runner source preparation previously failed")
        registered_tag = data["tag"]
        build_events.register(registered_tag)
        permit = f"{invocation}/{data['sequence']}"
        preparation = {
            key: data[key]
            for key in (
                "project",
                "location",
                "sequence",
                "activity_attempt",
                "config_digest",
            )
        }
        previous_generation = intent.generation
        await _call(
            claim_build_budget(client, config, request.repository, permit), data
        )
        if data["phase"] == "ready":
            data = {**data, "phase": "submitting"}
            intent = await _call(
                client.save_intent(name, data, intent.generation), data
            )
            owned_submission_generation = intent.generation
            verify_build_admission(request)
            submission_attempted = True
            try:
                build = await _call(client.create(data["config"]), data)
            except BuildRejected:
                submission_attempted = False
                raise
            data = {**data, "phase": "accepted", "build_id": build["id"]}
            intent = await _call(
                client.save_intent(name, data, intent.generation), data
            )
            if not _matches(build, data["config"]):
                await _call(client.cancel(data["build_id"]), data)
                raise RuntimeError(
                    "accepted runner build differs from trusted configuration"
                )
        elif data["phase"] == "submitting":
            build = await _recover(client, data)
            data = {**data, "phase": "accepted", "build_id": build["id"]}
            intent = await _call(
                client.save_intent(name, data, intent.generation), data
            )
        build = {}

        async def snapshot() -> bool:
            """Read provider results after registration, a notice or reconnect."""
            nonlocal build
            build = await _call(client.get(data["build_id"]), data)
            if not _matches(build, data["config"]):
                await _call(client.cancel(data["build_id"]), data)
                raise RuntimeError(
                    "runner build status changed source or configuration"
                )
            return build.get("status") in TERMINAL

        remaining = deadline - time.time()
        try:
            await _wait_for_event(
                build_events.wait_until(data["tag"], snapshot), data, remaining
            )
        except TimeoutError:
            async with asyncio.timeout(FINAL_SNAPSHOT_SECONDS):
                ready_at_deadline = await snapshot()
            if not ready_at_deadline:
                raise TimeoutError(
                    "runner build exhausted its activity budget"
                ) from None
        status = build["status"]
        data = {**data, "terminal": status}
        intent = await _call(client.save_intent(name, data, intent.generation), data)
        await _call(complete_build_budget(client, permit), data)
        await _call(
            client.delete_source(data["source_name"], data["source_generation"]),
            data,
        )
        if status != "SUCCESS":
            steps = build.get("steps", [])
            if (
                status == "FAILURE"
                and steps[0].get("status") == "SUCCESS"
                and steps[1].get("status") == "FAILURE"
                and str(steps[1].get("exitCode")) == "42"
            ):
                raise ApplicationError(
                    "committed runner toolchain differs from the request",
                    non_retryable=True,
                )
            raise RuntimeError("managed runner image build failed")
        images = build.get("results", {}).get("images", [])
        if len(images) != 1 or images[0].get("name") != request.tag:
            raise RuntimeError("managed runner build returned a foreign image")
        image_digest = images[0].get("digest", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
            raise RuntimeError("managed runner build has no immutable image digest")
        return request.repository + "@" + image_digest
    except (asyncio.CancelledError, TimeoutError):
        if (
            not submission_attempted
            and permit is not None
            and preparation is not None
            and await _call(
                _abandon_pre_submission(
                    client,
                    name,
                    permit,
                    preparation,
                    previous_generation,
                    owned_submission_generation,
                ),
                preparation,
            )
        ):
            raise
        if intent is not None:
            data = intent.data
            if data["phase"] == "submitting":
                build = await _recover(client, data, initial_snapshot=True)
                data = {**data, "phase": "accepted", "build_id": build["id"]}
                intent = await _call(
                    client.save_intent(name, data, intent.generation), data
                )
            if data.get("build_id"):
                await _call(client.cancel(data["build_id"]), data)
                await _call(
                    client.delete_source(
                        data["source_name"], data["source_generation"]
                    ),
                    data,
                )
        raise
    except Exception:
        if not submission_attempted and permit is not None and preparation is not None:
            await _call(
                _abandon_pre_submission(
                    client,
                    name,
                    permit,
                    preparation,
                    previous_generation,
                    owned_submission_generation,
                ),
                preparation,
            )
        raise
    finally:
        if registered_tag is not None:
            build_events.unregister(registered_tag)
        if own_client:
            await client.close()
