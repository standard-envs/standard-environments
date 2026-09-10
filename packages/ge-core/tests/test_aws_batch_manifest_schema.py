import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ge_core.aws_batch.image_schema import check_manifest_schema
from ge_core.gcp_batch.manifest import MANIFEST_SCHEMA_LABEL, manifest_schema_hash
from ge_core.gcp_batch.registry import RegistryImageResolver
from ge_core.runner_contract import RUNNER_CONTRACT_LABEL

RECORDED = json.loads(
    (Path(__file__).parent / "fixtures/artifact-registry-sidecar.json").read_text()
)
IMAGE = RECORDED["reference"]
#: A second, distinct-digest reference for multi-region contract tests --
#: the central registry is region-agnostic, so any well-formed AR reference works.
IMAGE_B = (
    "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/harbor-egress-sidecar@sha256:"
    + "d" * 64
)


@pytest.mark.parametrize("label", [None, "current", "stale"])
async def test_recorded_artifact_registry_manifest_preserves_schema_contract(label):
    def respond(request):
        assert request.headers["Authorization"] == "Bearer puller"
        if "/blobs/" in request.url.path:
            config = json.loads(json.dumps(RECORDED["config"]))
            labels = config.setdefault("config", {}).setdefault("Labels", {})
            labels.pop(MANIFEST_SCHEMA_LABEL, None)
            if label is not None:
                labels[MANIFEST_SCHEMA_LABEL] = (
                    manifest_schema_hash() if label == "current" else label
                )
            return httpx.Response(200, json=config)
        return httpx.Response(200, json=RECORDED["platform_manifest"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        resolver = RegistryImageResolver(
            token=AsyncMock(return_value="puller"), http=http
        )
        if label == "stale":
            with pytest.raises(ValueError, match="different manifest schema"):
                await check_manifest_schema(resolver, IMAGE)
        else:
            await check_manifest_schema(resolver, IMAGE)


async def test_unreadable_registry_schema_is_not_cached_as_a_missing_label(caplog):
    replies = iter(
        [
            httpx.Response(503),
            httpx.Response(200, json=RECORDED["platform_manifest"]),
            httpx.Response(
                200, json={"config": {"Labels": {MANIFEST_SCHEMA_LABEL: "stale"}}}
            ),
        ]
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: next(replies))
    ) as http:
        resolver = RegistryImageResolver(
            token=AsyncMock(return_value="puller"), http=http
        )
        await check_manifest_schema(resolver, IMAGE)
        assert "not checked" in caplog.text
        with pytest.raises(ValueError, match="different manifest schema"):
            await check_manifest_schema(resolver, IMAGE)


def _region(name: str, runner_image: str, *, registry_secret_arn: str | None = None):
    """233c: adapted for the 289 central-registry shape -- a real
    `registry_secret_arn` is still required by `AwsBatchSettings.missing()`,
    even though the schema check itself no longer reads it."""
    from ge_core.aws_batch.models import RegionConfig

    return RegionConfig(
        region=name,
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_cluster="ac",
        grader_cluster="gc",
        agent_definition="ad",
        grader_definition="gd",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image=runner_image,
        egress_sidecar_image=IMAGE,
        registry_secret_arn=(
            registry_secret_arn
            or f"arn:aws:secretsmanager:{name}:111111111111:secret:ge/registry/{name}"
        ),
        enabled=True,
    )


def _runner(tmp_path, regions, *, home_region: str = "us-east-2"):
    """233c: adapted for 289 -- `settings.registry` is now mandatory for
    `ensure_ready()`'s schema check, and `registry_credentials` is stubbed
    the way `test_ensure_ready_checks_the_central_runner_schema_before_launch`
    does, bypassing real credential minting."""
    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import AwsBatchSettings, RegistrySettings

    settings = AwsBatchSettings(
        account_id="111111111111",
        home_region=home_region,
        regions=regions,
        enabled=True,
        registry=RegistrySettings(
            audience="audience",
            puller_service_account="puller",
            authorized_regions=[r.region for r in regions],
        ),
    )
    clients = SimpleNamespace(
        call=AsyncMock(return_value={"Account": "111111111111"}),
        settings=settings,
        check_account=AsyncMock(),
    )
    runner = AwsBatchRunner(
        tmp_path / "runs",
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=clients,
    )
    runner._control = lambda: None
    runner.registry_credentials = AsyncMock()
    return runner


def _ensure_ready_runner(tmp_path):
    return _runner(tmp_path, [_region("us-east-2", IMAGE)])


async def test_ensure_ready_checks_the_central_runner_schema_before_launch(
    tmp_path, monkeypatch
):
    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import (
        AwsBatchSettings,
        RegionConfig,
        RegistrySettings,
    )

    region = RegionConfig(
        region="us-east-2",
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_definition="ad",
        grader_definition="gd",
        agent_cluster="ac",
        grader_cluster="gc",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image=IMAGE,
        egress_sidecar_image=IMAGE,
        registry_secret_arn="arn:aws:secretsmanager:us-east-2:111111111111:secret:ge/registry/awsbatch/us-east-2-test",
    )
    settings = AwsBatchSettings(
        account_id="111111111111",
        enabled=True,
        regions=[region],
        registry=RegistrySettings(audience="audience", puller_service_account="puller"),
    )
    runner = AwsBatchRunner(
        tmp_path,
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=SimpleNamespace(check_account=AsyncMock(), settings=settings),
    )
    runner._control = lambda: None
    runner.registry_credentials = AsyncMock()
    check = AsyncMock(side_effect=ValueError("different manifest schema"))
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", check
    )
    with pytest.raises(ValueError, match="different manifest schema"):
        await runner.ensure_ready()
    assert isinstance(check.await_args.args[0], RegistryImageResolver)
    assert check.await_args.args[1] == IMAGE


async def test_contract_reasons_is_empty_before_anything_has_been_checked(
    tmp_path,
) -> None:
    """233c: read-only -- never triggers a registry read or mints credentials
    on its own; readiness only reports what a real `ensure_ready()` found."""
    runner = _ensure_ready_runner(tmp_path)

    reasons = await runner.contract_reasons()

    assert reasons == []
    runner.clients.call.assert_not_called()


async def test_contract_reasons_surfaces_a_behind_contract_mismatch(
    tmp_path, monkeypatch
) -> None:
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={RUNNER_CONTRACT_LABEL: "image-contract"}),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: "worker-contract",
    )

    await runner.ensure_ready()
    reasons = await runner.contract_reasons()

    assert len(reasons) == 1
    assert "runner_image_behind_contract" in reasons[0]
    assert "image-contract" in reasons[0]
    assert "worker-contract" in reasons[0]


async def test_contract_reasons_is_empty_on_a_matching_contract(
    tmp_path, monkeypatch
) -> None:
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={RUNNER_CONTRACT_LABEL: "same-contract"}),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: "same-contract",
    )

    await runner.ensure_ready()

    assert await runner.contract_reasons() == []


async def test_contract_reasons_names_one_reason_per_mismatched_region(
    tmp_path, monkeypatch
) -> None:
    east_image = IMAGE
    west_image = IMAGE_B
    runner = _runner(
        tmp_path,
        [_region("us-east-2", east_image), _region("us-west-2", west_image)],
    )
    labels_by_image = {
        east_image: {RUNNER_CONTRACT_LABEL: "east-contract"},
        west_image: {RUNNER_CONTRACT_LABEL: "same-contract"},
    }

    async def fake_check(images, image):
        return labels_by_image[image]

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: "same-contract",
    )

    await runner.ensure_ready()
    reasons = await runner.contract_reasons()

    assert len(reasons) == 1
    assert "east-contract" in reasons[0]


async def test_an_unknown_worker_or_image_contract_logs_once_at_info(
    tmp_path, monkeypatch, caplog
) -> None:
    """233c: missing/unknown means no reason, but it is visible in the log at
    INFO -- never a WARNING."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={RUNNER_CONTRACT_LABEL: "image-contract"}),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: None,
    )

    with caplog.at_level("INFO"):
        await runner.ensure_ready()

    assert await runner.contract_reasons() == []
    info_lines = [
        r
        for r in caplog.records
        if r.levelname == "INFO" and "contract not compared" in r.message
    ]
    assert len(info_lines) == 1
    assert "worker unknown" in info_lines[0].message
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
