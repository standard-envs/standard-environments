import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from ge_core.aws_batch.image_schema import check_manifest_schema
from ge_core.gcp_batch.manifest import MANIFEST_SCHEMA_LABEL, manifest_schema_hash
from ge_core.gcp_batch.registry import RegistryImageResolver

RECORDED = json.loads(
    (Path(__file__).parent / "fixtures/artifact-registry-sidecar.json").read_text()
)
IMAGE = RECORDED["reference"]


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


async def test_ensure_ready_checks_the_central_runner_schema_before_launch(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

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
