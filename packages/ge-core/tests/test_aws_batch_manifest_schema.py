import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_core.aws_batch.image_schema import check_manifest_schema
from ge_core.gcp_batch.manifest import MANIFEST_SCHEMA_LABEL, manifest_schema_hash

IMAGE = "111111111111.dkr.ecr.us-east-2.amazonaws.com/ge-runner@sha256:" + "a" * 64


def _clients(config_digest="sha256:" + "b" * 64):
    manifest = json.dumps({"config": {"digest": config_digest}})

    async def call(service, region, method, **kwargs):
        if method == "batch_get_image":
            return {"images": [{"imageManifest": manifest}]}
        if method == "get_download_url_for_layer":
            return {"downloadUrl": "https://example.invalid/blob"}
        raise AssertionError(method)

    return SimpleNamespace(call=AsyncMock(side_effect=call))


async def test_matching_schema_label_is_accepted():
    async def fetch(url):
        return json.dumps(
            {"config": {"Labels": {MANIFEST_SCHEMA_LABEL: manifest_schema_hash()}}}
        ).encode()

    await check_manifest_schema(_clients(), "us-east-2", IMAGE, fetch=fetch)


async def test_mismatched_schema_label_refuses_the_image():
    """229a #7: an AWS runner image whose baked schema disagrees with this
    worker must be refused before launch, the way the GCP lane refuses one."""

    async def fetch(url):
        return json.dumps(
            {"config": {"Labels": {MANIFEST_SCHEMA_LABEL: "stale-hash"}}}
        ).encode()

    with pytest.raises(ValueError, match="different manifest schema"):
        await check_manifest_schema(_clients(), "us-east-2", IMAGE, fetch=fetch)


async def test_missing_label_is_treated_as_pre_229a_and_allowed():
    async def fetch(url):
        return json.dumps({"config": {"Labels": {}}}).encode()

    await check_manifest_schema(_clients(), "us-east-2", IMAGE, fetch=fetch)


async def test_an_unreadable_image_does_not_block_launch():
    """A registry hiccup or a missing IAM permission must not hard-fail
    every launch; only a proven mismatch does."""
    clients = SimpleNamespace(call=AsyncMock(return_value={"images": []}))
    await check_manifest_schema(clients, "us-east-2", IMAGE, fetch=AsyncMock())


def _region(region: str, image: str, *, enabled: bool = True):
    from ge_core.aws_batch.models import RegionConfig

    return RegionConfig(
        region=region,
        bucket=f"bucket-{region}",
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
        runner_image=image,
        egress_sidecar_image=(
            f"111111111111.dkr.ecr.{region}.amazonaws.com/ge-sidecar@sha256:" + "c" * 64
        ),
        enabled=enabled,
    )


def _runner(tmp_path, regions, *, home_region="us-east-2"):
    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import AwsBatchSettings

    settings = AwsBatchSettings(
        account_id="111111111111",
        home_region=home_region,
        regions=regions,
        enabled=True,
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
    runner._control = lambda: SimpleNamespace()
    return runner


async def test_ensure_ready_refuses_a_mismatched_runner_image(tmp_path, monkeypatch):
    """229a #7: `ensure_ready()` must check the home region's runner image
    once, before any job launches, the way the GCP lane does."""
    runner = _runner(tmp_path, [_region("us-east-2", IMAGE)])

    checked = []

    async def fake_check(check_clients, check_region, image):
        checked.append((check_region, image))
        raise ValueError("runner image was built for a different manifest schema")

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    with pytest.raises(ValueError, match="different manifest schema"):
        await runner.ensure_ready()
    assert checked == [("us-east-2", IMAGE)]


async def test_ensure_ready_refuses_a_non_home_region_stale_image(
    tmp_path, monkeypatch
):
    """233b review (Macroscope, PR 291): admission may place a job in any
    enabled region, not only home, so a non-home region still pinned to a
    pre-233b image must refuse readiness too, naming that region's image --
    before the fix, only the home region was checked and this passed."""
    stale_image = (
        "111111111111.dkr.ecr.us-west-2.amazonaws.com/ge-runner@sha256:" + "d" * 64
    )
    runner = _runner(
        tmp_path,
        [
            _region("us-east-2", IMAGE),
            _region("us-west-2", stale_image),
        ],
    )

    async def fake_check(check_clients, check_region, image):
        if image == stale_image:
            raise ValueError(
                f"runner image {image} was built for a different manifest schema"
            )

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    with pytest.raises(ValueError, match=r"different manifest schema") as excinfo:
        await runner.ensure_ready()
    assert "us-west-2" in str(excinfo.value)


async def test_ensure_ready_checks_regions_sharing_a_digest_once(tmp_path, monkeypatch):
    """Two regions pinned to the same image digest cost one ECR fetch, not
    one per region (233b review)."""
    shared_digest = "e" * 64
    east_image = (
        f"111111111111.dkr.ecr.us-east-2.amazonaws.com/ge-runner@sha256:{shared_digest}"
    )
    west_image = (
        f"111111111111.dkr.ecr.us-west-2.amazonaws.com/ge-runner@sha256:{shared_digest}"
    )
    runner = _runner(
        tmp_path,
        [
            _region("us-east-2", east_image),
            _region("us-west-2", west_image),
        ],
    )

    checked = []

    async def fake_check(check_clients, check_region, image):
        checked.append((check_region, image))

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    await runner.ensure_ready()
    assert checked == [("us-east-2", east_image)]
