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
from ge_core.aws_batch.image_schema import (
    check_manifest_schema,
    read_runner_image_labels,
)
from ge_core.gcp_batch.manifest import (
    BUILT_AT_LABEL,
    MANIFEST_SCHEMA_LABEL,
    SOURCE_COMMIT_LABEL,
    manifest_schema_hash,
)

IMAGE = "111111111111.dkr.ecr.us-east-2.amazonaws.com/ge-runner@sha256:" + "a" * 64
IMAGE_B = "111111111111.dkr.ecr.us-west-2.amazonaws.com/ge-runner@sha256:" + "d" * 64
#: Same digest as IMAGE, replicated to a second region's own ECR host --
#: settings validation requires each region's own registry prefix.
IMAGE_SAME_DIGEST_AS_A = (
    "111111111111.dkr.ecr.us-west-2.amazonaws.com/ge-runner@sha256:" + "a" * 64
)


def _region(name, runner_image):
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
        egress_sidecar_image=(
            f"111111111111.dkr.ecr.{name}.amazonaws.com/ge-sidecar@sha256:" + "c" * 64
        ),
        enabled=True,
    )


def _runner(tmp_path, regions, *, home_region="us-east-2"):
    """An `AwsBatchRunner` wired for `ensure_ready()`, schema check unmocked."""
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


def _ensure_ready_runner(tmp_path):
    return _runner(tmp_path, [_region("us-east-2", IMAGE)])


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


async def test_a_null_config_blob_is_treated_as_unreadable():
    """233a review round 2 finding 2: a decoded top-level config that is not
    an object (here: JSON `null`) must fail open, not raise AttributeError."""

    async def fetch(url):
        return b"null"

    labels = await read_runner_image_labels(_clients(), "us-east-2", IMAGE, fetch=fetch)
    assert labels is None
    await check_manifest_schema(_clients(), "us-east-2", IMAGE, fetch=fetch)


async def test_a_null_nested_config_is_treated_as_no_labels():
    """233a review round 2 finding 2: `"config": null` must yield an empty
    label set, not raise AttributeError calling .get() on None."""

    async def fetch(url):
        return json.dumps({"config": None}).encode()

    labels = await read_runner_image_labels(_clients(), "us-east-2", IMAGE, fetch=fetch)
    assert labels == {}
    await check_manifest_schema(_clients(), "us-east-2", IMAGE, fetch=fetch)


async def test_ensure_ready_continues_past_a_null_config_blob(tmp_path, monkeypatch):
    """233a review round 2 finding 2: the same malformed blob must not raise
    out of `ensure_ready()`."""
    runner = _ensure_ready_runner(tmp_path)
    manifest = json.dumps({"config": {"digest": "sha256:" + "b" * 64}})

    async def call(service, region, method, **kwargs):
        if method == "batch_get_image":
            return {"images": [{"imageManifest": manifest}]}
        if method == "get_download_url_for_layer":
            return {"downloadUrl": "https://example.invalid/blob"}
        raise AssertionError(method)

    runner.clients.call = AsyncMock(side_effect=call)
    monkeypatch.setattr(
        "ge_core.aws_batch.image_schema._fetch_url", AsyncMock(return_value=b"null")
    )

    await runner.ensure_ready()  # must not raise

    assert runner.runner_image_info == {}


async def test_ensure_ready_refuses_a_mismatched_runner_image(tmp_path, monkeypatch):
    """229a #7: `ensure_ready()` must check the home region's runner image
    once, before any job launches, the way the GCP lane does."""
    runner = _ensure_ready_runner(tmp_path)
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


async def test_read_runner_image_labels_returns_the_raw_label_dict():
    async def fetch(url):
        return json.dumps(
            {
                "config": {
                    "Labels": {SOURCE_COMMIT_LABEL: "abc1234", BUILT_AT_LABEL: "t"}
                }
            }
        ).encode()

    labels = await read_runner_image_labels(_clients(), "us-east-2", IMAGE, fetch=fetch)
    assert labels == {SOURCE_COMMIT_LABEL: "abc1234", BUILT_AT_LABEL: "t"}


async def test_read_runner_image_labels_is_none_when_unreadable():
    clients = SimpleNamespace(call=AsyncMock(return_value={"images": []}))
    result = await read_runner_image_labels(
        clients, "us-east-2", IMAGE, fetch=AsyncMock()
    )
    assert result is None


async def test_ensure_ready_surfaces_runner_image_provenance(tmp_path, monkeypatch):
    """233a: labels are read into `runner_image_info` after a clean schema
    check, never a refusal on their own."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={SOURCE_COMMIT_LABEL: "abc1234", BUILT_AT_LABEL: "t"}),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )

    await runner.ensure_ready()

    assert runner.runner_image_info == {
        "us-east-2": {
            "digest": IMAGE,
            "source_commit": "abc1234",
            "source_branch": None,
            "built_at": "t",
        }
    }


async def test_ensure_ready_warns_but_still_succeeds_on_a_non_ancestor_commit(
    tmp_path, monkeypatch, caplog
):
    """233a rescope: a non-ancestor image only warns, never refuses."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={SOURCE_COMMIT_LABEL: "bbbbbbb"}),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "aaaaaaa",
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.is_ancestor",
        lambda *a, **k: False,
    )

    with caplog.at_level("WARNING"):
        await runner.ensure_ready()  # must not raise

    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any("bbbbbbb" in m and "aaaaaaa" in m for m in warnings)


async def test_ensure_ready_warns_only_once_per_digest(tmp_path, monkeypatch, caplog):
    """233a review #3: the WARNING is gated per digest, not per call --
    even across repeated successful reads of the same digest."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "aaaaaaa",
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.is_ancestor",
        lambda *a, **k: False,
    )
    by_digest = {IMAGE.rpartition("@")[2]: {SOURCE_COMMIT_LABEL: "bbbbbbb"}}

    with caplog.at_level("WARNING"):
        await runner._surface_runner_image_provenance(by_digest)
        await runner._surface_runner_image_provenance(by_digest)
        await runner._surface_runner_image_provenance(by_digest)

    warnings = [
        r.message
        for r in caplog.records
        if r.levelname == "WARNING" and "not an ancestor" in r.message
    ]
    assert len(warnings) == 1


async def test_ensure_ready_tolerates_missing_labels_silently(
    tmp_path, monkeypatch, caplog
):
    """233a: an image built before this change has no labels; no warning."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels",
        AsyncMock(return_value=None),
    )

    with caplog.at_level("WARNING"):
        await runner.ensure_ready()

    assert runner.runner_image_info == {}
    assert not any(
        "not an ancestor" in r.message
        for r in caplog.records
        if r.levelname == "WARNING"
    )


@pytest.mark.parametrize(
    "malformed_commit",
    [12345670, ["abc1234"], "abc123\x00"],
    ids=["int", "list", "nul-byte"],
)
async def test_ensure_ready_tolerates_a_malformed_source_commit_label(
    tmp_path, monkeypatch, malformed_commit
):
    """233a review round 3 #2: a syntactically valid config whose
    ge.source_commit is the wrong type or contains a NUL must not escape
    the awaited provenance probe -- ensure_ready() completes cleanly."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={SOURCE_COMMIT_LABEL: malformed_commit}),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )

    await runner.ensure_ready()  # must not raise

    assert runner.runner_image_info["us-east-2"]["source_commit"] is None


async def test_check_manifest_schema_returns_the_fetched_labels_for_reuse():
    """233a review finding 1: the caller reuses these labels instead of a
    second `_image_config_labels` round trip for provenance."""

    async def fetch(url):
        return json.dumps(
            {
                "config": {
                    "Labels": {
                        MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
                        SOURCE_COMMIT_LABEL: "abc1234",
                    }
                }
            }
        ).encode()

    labels = await check_manifest_schema(_clients(), "us-east-2", IMAGE, fetch=fetch)
    assert labels == {
        MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
        SOURCE_COMMIT_LABEL: "abc1234",
    }


async def test_ensure_ready_fetches_the_runner_image_config_exactly_once(
    tmp_path, monkeypatch
):
    """233a review finding 1: batch_get_image and the layer-URL call must
    each run once per digest -- not once for schema and again for provenance."""
    runner = _ensure_ready_runner(tmp_path)
    call_counts: dict[str, int] = {}
    manifest = json.dumps({"config": {"digest": "sha256:" + "b" * 64}})

    async def call(service, region, method, **kwargs):
        call_counts[method] = call_counts.get(method, 0) + 1
        if method == "batch_get_image":
            return {"images": [{"imageManifest": manifest}]}
        if method == "get_download_url_for_layer":
            return {"downloadUrl": "https://example.invalid/blob"}
        raise AssertionError(method)

    runner.clients.call = AsyncMock(side_effect=call)
    monkeypatch.setattr(
        "ge_core.aws_batch.image_schema._fetch_url",
        AsyncMock(
            return_value=json.dumps(
                {
                    "config": {
                        "Labels": {
                            MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
                            SOURCE_COMMIT_LABEL: "abc1234",
                        }
                    }
                }
            ).encode()
        ),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )

    await runner.ensure_ready()

    assert call_counts == {"batch_get_image": 1, "get_download_url_for_layer": 1}
    assert runner.runner_image_info["us-east-2"]["source_commit"] == "abc1234"


async def test_provenance_read_tolerates_a_botocore_transport_error(tmp_path):
    """233a review finding 2: a transport/credential fault (BotoCoreError,
    e.g. EndpointConnectionError) must fail open, not propagate."""
    from botocore.exceptions import EndpointConnectionError

    runner = _ensure_ready_runner(tmp_path)

    async def call(service, region, method, **kwargs):
        raise EndpointConnectionError(endpoint_url="https://example.invalid")

    runner.clients.call = AsyncMock(side_effect=call)

    await runner.ensure_ready()  # must not raise

    assert runner.runner_image_info == {}


async def test_ensure_ready_reads_the_home_digest_only_once_on_failure(tmp_path):
    """233a review finding 4: a failed home-region read is recorded as a
    sentinel so the same digest is not read a second time in this call."""
    from botocore.exceptions import EndpointConnectionError

    runner = _ensure_ready_runner(tmp_path)
    attempts = 0

    async def call(service, region, method, **kwargs):
        nonlocal attempts
        if method == "batch_get_image":
            attempts += 1
        raise EndpointConnectionError(endpoint_url="https://example.invalid")

    runner.clients.call = AsyncMock(side_effect=call)

    await runner.ensure_ready()  # must not raise

    assert attempts == 1  # the schema check's own attempt, never repeated
    assert runner.runner_image_info == {}


async def test_ensure_ready_gives_each_region_its_own_provenance_record(
    tmp_path, monkeypatch
):
    """233a review finding 4: regions may pin different digests -- each gets
    its own runner_image_info entry."""
    runner = _runner(
        tmp_path, [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_B)]
    )

    # After PR 291 every region's image is schema-checked, so each check's
    # labels are that region's provenance; no separate label read happens.
    async def fake_check(clients, region, image):
        return {SOURCE_COMMIT_LABEL: "3333333" if image == IMAGE_B else "abc1234"}

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    calls = []

    async def fake_read(clients, region, image):
        calls.append((region, image))
        return {SOURCE_COMMIT_LABEL: "3333333"}

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels", fake_read
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )

    await runner.ensure_ready()

    assert runner.runner_image_info["us-east-2"]["source_commit"] == "abc1234"
    assert runner.runner_image_info["us-west-2"]["source_commit"] == "3333333"
    assert calls == []


async def test_ensure_ready_shares_one_fetch_for_regions_pinning_the_same_digest(
    tmp_path, monkeypatch
):
    """233a review finding 4: identical digests across regions share one
    fetch instead of one per region."""
    runner = _runner(
        tmp_path,
        [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_SAME_DIGEST_AS_A)],
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={SOURCE_COMMIT_LABEL: "abc1234"}),
    )
    calls = []

    async def fake_read(clients, region, image):
        calls.append((region, image))
        return {SOURCE_COMMIT_LABEL: "abc1234"}

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels", fake_read
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )

    await runner.ensure_ready()

    assert calls == []  # us-west-2 shares us-east-2's (home) already-fetched labels
    assert runner.runner_image_info["us-east-2"]["source_commit"] == "abc1234"
    assert runner.runner_image_info["us-west-2"]["source_commit"] == "abc1234"


async def test_the_info_and_warning_lines_log_once_across_regions_sharing_a_digest(
    tmp_path, monkeypatch, caplog
):
    """233a review round 2 finding 1: the same digest mirrored in two
    regional ECRs (different hosts) must log INFO/WARNING once, not twice --
    the gates key on the digest, not the full repo@digest reference."""
    runner = _runner(
        tmp_path,
        [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_SAME_DIGEST_AS_A)],
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema",
        AsyncMock(return_value={SOURCE_COMMIT_LABEL: "bbbbbbb"}),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "aaaaaaa",
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.is_ancestor",
        lambda *a, **k: False,
    )

    with caplog.at_level("INFO"):
        await runner.ensure_ready()

    info_lines = [
        r.message
        for r in caplog.records
        if r.levelname == "INFO" and "built from" in r.message
    ]
    warning_lines = [
        r.message
        for r in caplog.records
        if r.levelname == "WARNING" and "not an ancestor" in r.message
    ]
    assert len(info_lines) == 1
    assert len(warning_lines) == 1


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
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", check
    )
    with pytest.raises(ValueError, match="different manifest schema"):
        await runner.ensure_ready()
    assert isinstance(check.await_args.args[0], RegistryImageResolver)
    assert check.await_args.args[1] == IMAGE
    await runner.ensure_ready()
    assert checked == [("us-east-2", east_image)]
