import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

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
from ge_core.gcp_batch.registry import RegistryImageResolver
from ge_core.runner_contract import HARBOR_COMMIT_LABEL, contract_digest

IMAGE = (
    "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/runner-us-east-2@sha256:"
    + "a" * 64
)
IMAGE_B = (
    "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/runner-us-west-2@sha256:"
    + "d" * 64
)
#: The same digest under a different central repository reference.
IMAGE_SAME_DIGEST_AS_A = (
    "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/runner-us-west-2@sha256:"
    + "a" * 64
)

#: 426: fake images carry the two ingredient labels the Dockerfile bakes; a
#: distinct Harbor commit per fixture gives each image its own contract.
IMAGE_PIN, WORKER_PIN, SAME_PIN, EAST_PIN = "1" * 40, "2" * 40, "3" * 40, "4" * 40


def _image_labels(harbor_commit: str) -> dict[str, str]:
    return {
        MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
        HARBOR_COMMIT_LABEL: harbor_commit,
    }


def _contract_for(harbor_commit: str) -> str:
    return contract_digest(
        manifest_schema=manifest_schema_hash(), harbor_commit=harbor_commit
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
            "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/sidecar@sha256:"
            + "c" * 64
        ),
        registry_secret_arn=f"arn:aws:secretsmanager:{name}:111111111111:secret:ge/registry/awsbatch/{name}-test",
        enabled=True,
    )


def _runner(tmp_path, regions, *, home_region="us-east-2"):
    """An `AwsBatchRunner` wired for `ensure_ready()`, schema check unmocked."""
    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import AwsBatchSettings, RegistrySettings

    settings = AwsBatchSettings(
        account_id="111111111111",
        home_region=home_region,
        registry=RegistrySettings(
            audience="audience",
            puller_service_account="puller",
            authorized_regions=[r.region for r in regions],
        ),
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
    runner.registry_credentials = AsyncMock()
    return runner


def _ensure_ready_runner(tmp_path):
    return _runner(tmp_path, [_region("us-east-2", IMAGE)])


def _resolver(fetch):
    async def respond(request):
        if "/blobs/" in request.url.path:
            return httpx.Response(200, content=await fetch(str(request.url)))
        return httpx.Response(200, json={"config": {"digest": "sha256:" + "b" * 64}})

    return RegistryImageResolver(
        token=AsyncMock(return_value="puller"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )


def _install_resolver(monkeypatch, resolver):
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.RegistryImageResolver",
        lambda **kwargs: resolver,
    )


async def test_matching_schema_label_is_accepted():
    async def fetch(url):
        return json.dumps(
            {"config": {"Labels": {MANIFEST_SCHEMA_LABEL: manifest_schema_hash()}}}
        ).encode()

    await check_manifest_schema(_resolver(fetch), IMAGE)


async def test_mismatched_schema_label_refuses_the_image():
    """229a #7: an AWS runner image whose baked schema disagrees with this
    worker must be refused before launch, the way the GCP lane refuses one."""

    async def fetch(url):
        return json.dumps(
            {"config": {"Labels": {MANIFEST_SCHEMA_LABEL: "stale-hash"}}}
        ).encode()

    with pytest.raises(ValueError, match="different manifest schema"):
        await check_manifest_schema(_resolver(fetch), IMAGE)


async def test_missing_label_is_treated_as_pre_229a_and_allowed():
    async def fetch(url):
        return json.dumps({"config": {"Labels": {}}}).encode()

    await check_manifest_schema(_resolver(fetch), IMAGE)


async def test_an_unreadable_image_does_not_block_launch():
    fetch = AsyncMock(side_effect=httpx.ConnectError("registry unavailable"))
    await check_manifest_schema(_resolver(fetch), IMAGE)


async def test_a_null_config_blob_is_treated_as_unreadable():
    """233a review round 2 finding 2: a decoded top-level config that is not
    an object (here: JSON `null`) must fail open, not raise AttributeError."""

    async def fetch(url):
        return b"null"

    labels = await read_runner_image_labels(_resolver(fetch), IMAGE)
    assert labels is None
    await check_manifest_schema(_resolver(fetch), IMAGE)


async def test_a_null_nested_config_is_treated_as_no_labels():
    """233a review round 2 finding 2: `"config": null` must yield an empty
    label set, not raise AttributeError calling .get() on None."""

    async def fetch(url):
        return json.dumps({"config": None}).encode()

    labels = await read_runner_image_labels(_resolver(fetch), IMAGE)
    assert labels == {}
    await check_manifest_schema(_resolver(fetch), IMAGE)


async def test_ensure_ready_continues_past_a_null_config_blob(tmp_path, monkeypatch):
    runner = _ensure_ready_runner(tmp_path)
    _install_resolver(monkeypatch, _resolver(AsyncMock(return_value=b"null")))
    await runner.ensure_ready()
    assert runner.runner_image_info == {}


async def test_ensure_ready_refuses_a_mismatched_runner_image(tmp_path, monkeypatch):
    """229a #7: `ensure_ready()` must check the home region's runner image
    once, before any job launches, the way the GCP lane does."""
    runner = _ensure_ready_runner(tmp_path)
    checked = []

    async def fake_check(images, image):
        checked.append(image)
        raise ValueError("runner image was built for a different manifest schema")

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    with pytest.raises(ValueError, match="different manifest schema"):
        await runner.ensure_ready()
    assert checked == [IMAGE]


async def test_read_runner_image_labels_returns_the_raw_label_dict():
    async def fetch(url):
        return json.dumps(
            {
                "config": {
                    "Labels": {SOURCE_COMMIT_LABEL: "abc1234", BUILT_AT_LABEL: "t"}
                }
            }
        ).encode()

    labels = await read_runner_image_labels(_resolver(fetch), IMAGE)
    assert labels == {SOURCE_COMMIT_LABEL: "abc1234", BUILT_AT_LABEL: "t"}


async def test_read_runner_image_labels_is_none_when_unreadable():
    fetch = AsyncMock(side_effect=httpx.ConnectError("registry unavailable"))
    assert await read_runner_image_labels(_resolver(fetch), IMAGE) is None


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

    # Codex review round 1: subset match on the keys this test cares about,
    # so a later layer adding a key to the entry does not break it.
    entry = runner.runner_image_info["us-east-2"]
    assert entry["digest"] == IMAGE
    assert entry["source_commit"] == "abc1234"
    assert entry["source_branch"] is None
    assert entry["built_at"] == "t"
    # 233c: no `ge.runner_contract` label on this fixture -- tolerated.
    assert entry["contract_mismatch"] is None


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
        "ge_core.aws_batch.image_schema.read_runner_image_labels",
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
    second registry round trip for provenance."""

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

    labels = await check_manifest_schema(_resolver(fetch), IMAGE)
    assert labels == {
        MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
        SOURCE_COMMIT_LABEL: "abc1234",
    }


async def test_ensure_ready_fetches_the_runner_image_config_exactly_once(
    tmp_path, monkeypatch
):
    runner = _ensure_ready_runner(tmp_path)
    paths = []

    async def respond(request):
        assert request.headers["Authorization"] == "Bearer puller"
        paths.append(request.url.path)
        if "/blobs/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "config": {
                        "Labels": {
                            MANIFEST_SCHEMA_LABEL: manifest_schema_hash(),
                            SOURCE_COMMIT_LABEL: "abc1234",
                        }
                    }
                },
            )
        return httpx.Response(200, json={"config": {"digest": "sha256:" + "b" * 64}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        _install_resolver(
            monkeypatch,
            RegistryImageResolver(token=AsyncMock(return_value="puller"), http=http),
        )
        monkeypatch.setattr(
            "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
            lambda: "abc1234",
        )
        await runner.ensure_ready()
        await runner.ensure_ready()
    assert len(paths) == 2
    assert "/manifests/" in paths[0]
    assert "/blobs/" in paths[1]
    runner.clients.call.assert_not_awaited()
    assert runner.runner_image_info["us-east-2"]["source_commit"] == "abc1234"


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError("no route"), httpx.ReadTimeout("timeout")]
)
async def test_provenance_read_tolerates_a_registry_transport_error(
    tmp_path, monkeypatch, failure
):
    runner = _ensure_ready_runner(tmp_path)
    _install_resolver(monkeypatch, _resolver(AsyncMock(side_effect=failure)))
    await runner.ensure_ready()
    assert runner.runner_image_info == {}


async def test_ensure_ready_reads_the_home_digest_only_once_on_failure(
    tmp_path, monkeypatch
):
    runner = _ensure_ready_runner(tmp_path)
    attempts = []

    async def respond(request):
        attempts.append(request.url.path)
        raise httpx.ConnectError("no route")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        _install_resolver(
            monkeypatch,
            RegistryImageResolver(token=AsyncMock(return_value="puller"), http=http),
        )
        await runner.ensure_ready()
    assert len(attempts) == 1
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
    async def fake_check(images, image):
        return {SOURCE_COMMIT_LABEL: "3333333" if image == IMAGE_B else "abc1234"}

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    calls = []

    async def fake_read(images, image):
        calls.append(image)
        return {SOURCE_COMMIT_LABEL: "3333333"}

    monkeypatch.setattr(
        "ge_core.aws_batch.image_schema.read_runner_image_labels", fake_read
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

    async def fake_read(images, image):
        calls.append(image)
        return {SOURCE_COMMIT_LABEL: "abc1234"}

    monkeypatch.setattr(
        "ge_core.aws_batch.image_schema.read_runner_image_labels", fake_read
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
    """233a review round 2 finding 1: the same digest used under two
    repository references must log INFO/WARNING once, not twice --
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
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/runner-us-west-2@sha256:"
        + "d" * 64
    )
    runner = _runner(
        tmp_path,
        [
            _region("us-east-2", IMAGE),
            _region("us-west-2", stale_image),
        ],
    )

    async def fake_check(images, image):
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
    """Two regions pinned to the same image digest cost one registry fetch, not
    one per region (233b review)."""
    shared_digest = "e" * 64
    east_image = IMAGE.partition("@")[0] + f"@sha256:{shared_digest}"
    west_image = IMAGE_B.partition("@")[0] + f"@sha256:{shared_digest}"
    runner = _runner(
        tmp_path,
        [
            _region("us-east-2", east_image),
            _region("us-west-2", west_image),
        ],
    )

    checked = []

    async def fake_check(images, image):
        checked.append(image)

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.check_manifest_schema", fake_check
    )
    await runner.ensure_ready()
    assert checked == [east_image]


async def test_ensure_ready_tolerates_registry_credential_failure(
    tmp_path, monkeypatch
):
    from google.auth.exceptions import RefreshError

    runner = _ensure_ready_runner(tmp_path)
    token = AsyncMock(side_effect=RefreshError("puller token unavailable"))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: pytest.fail("registry request must wait for a token")
        )
    ) as http:
        _install_resolver(monkeypatch, RegistryImageResolver(token=token, http=http))
        await runner.ensure_ready()
    token.assert_awaited_once()
    assert runner.runner_image_info == {}


async def test_contract_reasons_is_empty_when_no_registry_is_configured(
    tmp_path,
) -> None:
    """233c review round 1 #1: no live call at all when AWS registry
    credentials aren't configured -- there is nothing to read a token for."""
    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.aws_batch.models import AwsBatchSettings

    settings = AwsBatchSettings(
        account_id="111111111111", regions=[_region("us-east-2", IMAGE)], enabled=True
    )
    runner = AwsBatchRunner(
        tmp_path / "runs",
        settings=settings,
        storage=LocalFileStorage(tmp_path / "cas"),
        clients=SimpleNamespace(
            call=AsyncMock(), settings=settings, check_account=AsyncMock()
        ),
    )

    reasons = await runner.contract_reasons()

    assert reasons == []
    runner.clients.call.assert_not_called()


async def test_contract_reasons_surfaces_a_behind_contract_mismatch(
    tmp_path, monkeypatch
) -> None:
    """233c review round 1 #1: `contract_reasons()` probes on its own, via
    the post-289 resolver -- `ensure_ready()` is never called on this path."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )

    async def fetch(url):
        return json.dumps({"config": {"Labels": _image_labels(IMAGE_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(fetch))

    reasons = await runner.contract_reasons()

    assert len(reasons) == 1
    assert "runner_image_behind_contract" in reasons[0]
    assert _contract_for(IMAGE_PIN) in reasons[0]
    assert _contract_for(WORKER_PIN) in reasons[0]


async def test_contract_reasons_is_empty_on_a_matching_contract(
    tmp_path, monkeypatch
) -> None:
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )

    async def fetch(url):
        return json.dumps({"config": {"Labels": _image_labels(SAME_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(fetch))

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
    #: Each image's own digest names its manifest request; a distinct fake
    #: config digest per image lets their blob (label) requests diverge too.
    config_digest_by_image = {
        east_image: "sha256:" + "1" * 64,
        west_image: "sha256:" + "2" * 64,
    }
    labels_by_image = {
        east_image: _image_labels(EAST_PIN),
        west_image: _image_labels(SAME_PIN),
    }

    async def respond(request):
        path = request.url.path
        if "/blobs/" in path:
            for image, digest in config_digest_by_image.items():
                if digest.rpartition(":")[2] in path:
                    return httpx.Response(
                        200, json={"config": {"Labels": labels_by_image[image]}}
                    )
            pytest.fail(f"unexpected blob request: {path}")
        for image, digest in config_digest_by_image.items():
            if image.rpartition(":")[2] in path:
                return httpx.Response(200, json={"config": {"digest": digest}})
        pytest.fail(f"unexpected manifest request: {path}")

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.RegistryImageResolver",
        lambda **kwargs: RegistryImageResolver(
            token=AsyncMock(return_value="puller"),
            http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )

    reasons = await runner.contract_reasons()

    assert len(reasons) == 1
    assert _contract_for(EAST_PIN) in reasons[0]


async def test_an_unknown_worker_or_image_contract_logs_once_at_info(
    tmp_path, monkeypatch, caplog
) -> None:
    """233c: missing/unknown means no reason, but it is visible in the log at
    INFO -- never a WARNING."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: None,
    )

    async def fetch(url):
        return json.dumps({"config": {"Labels": _image_labels(IMAGE_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(fetch))

    with caplog.at_level("INFO"):
        reasons = await runner.contract_reasons()

    assert reasons == []
    info_lines = [
        r
        for r in caplog.records
        if r.levelname == "INFO" and "contract not compared" in r.message
    ]
    assert len(info_lines) == 1
    assert "worker unknown" in info_lines[0].message
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_contract_reasons_probes_readiness_without_ensure_ready(
    tmp_path, monkeypatch
) -> None:
    """Codex review round 1 finding 1: the API process never calls
    ensure_ready() on this path, so contract_reasons() must probe on its
    own -- read-only, via the post-289 resolver, never the account check
    or registry_credentials.ensure()."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )

    async def fetch(url):
        return json.dumps({"config": {"Labels": _image_labels(IMAGE_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(fetch))

    reasons = await runner.contract_reasons()

    assert len(reasons) == 1
    assert _contract_for(IMAGE_PIN) in reasons[0]
    assert _contract_for(WORKER_PIN) in reasons[0]
    runner.clients.check_account.assert_not_called()
    runner.registry_credentials.ensure.assert_not_called()


async def test_a_probe_setup_failure_surfaces_as_a_readiness_reason_not_a_crash(
    tmp_path, monkeypatch
) -> None:
    """Codex review round 1 finding 2: a broken worker credential must not
    500 the whole readiness endpoint -- it becomes a named reason."""
    runner = _ensure_ready_runner(tmp_path)

    class BrokenTokenSource:
        def __init__(self, puller: str) -> None:
            pass

        async def __call__(self):
            raise ValueError("worker credential secret is malformed JSON")

    # The lane builds its one token source at construction; swap that instance.
    runner._token_source = BrokenTokenSource("puller@x.iam.gserviceaccount.com")

    reasons = await runner.contract_reasons()

    assert len(reasons) == 1
    assert reasons[0].startswith("awsbatch_probe_failed: ValueError")
    assert "malformed JSON" in reasons[0]


async def test_contract_reasons_is_cached_within_the_ttl_and_refreshes_after(
    tmp_path, monkeypatch
) -> None:
    """233c review round 1 finding 1: a readiness poll must not add a
    registry round trip per call."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner._monotonic", lambda: clock["now"]
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )
    runner = _ensure_ready_runner(tmp_path)
    calls = {"manifest": 0, "blob": 0}

    async def respond(request):
        path = request.url.path
        if "/blobs/" in path:
            calls["blob"] += 1
            return httpx.Response(
                200,
                json={"config": {"Labels": _image_labels(IMAGE_PIN)}},
            )
        calls["manifest"] += 1
        return httpx.Response(200, json={"config": {"digest": "sha256:" + "b" * 64}})

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.RegistryImageResolver",
        lambda **kwargs: RegistryImageResolver(
            token=AsyncMock(return_value="puller"),
            http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ),
    )

    for _ in range(3):
        await runner.contract_reasons()
    assert calls == {"manifest": 1, "blob": 1}

    clock["now"] += 61.0
    await runner.contract_reasons()
    assert calls == {"manifest": 2, "blob": 2}


def test_reset_contract_cache_clears_the_readiness_cache_and_schema_gate(
    tmp_path,
) -> None:
    """233c-2: a rebuilt image must flip readiness without a worker restart --
    the TODO this closed named `_schema_checked` explicitly (aws-batch.md)."""
    runner = _ensure_ready_runner(tmp_path)
    runner._contract_reasons_cache = (999999.0, ["stale reason"])
    runner._schema_checked = True

    runner.reset_contract_cache()

    assert runner._contract_reasons_cache is None
    assert runner._schema_checked is False


async def test_schema_mismatch_without_contract_label_requests_aws_rebuild(
    tmp_path, monkeypatch
):
    runner = _ensure_ready_runner(tmp_path)
    _install_resolver(
        monkeypatch,
        _resolver(
            AsyncMock(
                return_value=json.dumps(
                    {"config": {"Labels": {MANIFEST_SCHEMA_LABEL: "old-schema"}}}
                ).encode()
            )
        ),
    )
    reasons = await runner.contract_reasons()
    assert len(reasons) == 1
    assert reasons[0].startswith("runner_image_behind_contract:")
    assert "old-schema" in reasons[0]


def test_aws_adoption_repoints_every_enabled_region_and_invalidates_checks(tmp_path):
    runner = _runner(
        tmp_path, [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_B)]
    )
    runner._schema_checked = True
    runner._contract_reasons_cache = (999999999.0, ["old"])
    new_image = IMAGE.replace("a" * 64, "e" * 64)
    runner.adopt_runner_image(new_image)
    assert {r.runner_image for r in runner.regions.values()} == {new_image}
    assert runner.home is runner.regions["us-east-2"]
    assert runner.home.runner_image == new_image
    assert runner._schema_checked is False
    assert runner._contract_reasons_cache is None


async def test_verified_contract_images_requires_a_positive_label_match(
    tmp_path, monkeypatch
) -> None:
    """426 (Codex r2): a matching label verifies; another contract, an
    unreadable registry, or no registry verifies nothing."""
    runner = _ensure_ready_runner(tmp_path)
    runner.clients.call = AsyncMock(
        return_value={
            "jobDefinitions": [
                {"containerProperties": {"image": IMAGE}},
                {"containerProperties": {"image": IMAGE}},
            ]
        }
    )

    async def matching(url):
        return json.dumps({"config": {"Labels": _image_labels(SAME_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(matching))
    assert await runner.verified_contract_images(_contract_for(SAME_PIN)) == [IMAGE]
    assert await runner.verified_contract_images(_contract_for(WORKER_PIN)) == []

    async def unreadable(url):
        raise RuntimeError("registry down")

    _install_resolver(monkeypatch, _resolver(unreadable))
    assert await runner.verified_contract_images(_contract_for(SAME_PIN)) == []


async def test_verified_contract_images_read_the_job_definition_images(
    tmp_path, monkeypatch
) -> None:
    """Codex (PR 429): AWS Batch runs the job definition's image, so a CI tag
    the definitions do not name yet verifies nothing."""
    runner = _ensure_ready_runner(tmp_path)
    repository = IMAGE.partition("@")[0]
    published = f"{repository}@sha256:" + "c" * 64
    runner.clients.call = AsyncMock(
        return_value={
            "jobDefinitions": [
                {"containerProperties": {"image": IMAGE}},
                {"containerProperties": {"image": IMAGE}},
            ]
        }
    )

    async def matching(url):
        return json.dumps({"config": {"Labels": _image_labels(SAME_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(matching))

    verified = await runner.verified_contract_images(_contract_for(SAME_PIN))

    assert verified == [IMAGE], "only what the job definitions run is verified"
    assert published not in verified
    assert runner.clients.call.await_args.kwargs["jobDefinitions"] == ["ad", "gd"]


async def test_verified_contract_images_skip_a_definition_image_off_contract(
    tmp_path, monkeypatch
) -> None:
    runner = _ensure_ready_runner(tmp_path)
    stale = IMAGE.replace("a" * 64, "d" * 64)
    runner.clients.call = AsyncMock(
        return_value={
            "jobDefinitions": [
                {"containerProperties": {"image": stale}},
                {"containerProperties": {"image": stale}},
            ]
        }
    )

    async def matching(url):
        return json.dumps({"config": {"Labels": _image_labels(WORKER_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(matching))

    assert await runner.verified_contract_images(_contract_for(SAME_PIN)) == []


async def test_verified_contract_images_refuse_a_partial_definition_match(
    tmp_path, monkeypatch
) -> None:
    """CodeRabbit (PR 429): one stale definition means Batch still runs stale
    code, so a partial match must verify nothing."""
    runner = _ensure_ready_runner(tmp_path)
    stale = IMAGE.replace("a" * 64, "d" * 64)
    runner.clients.call = AsyncMock(
        return_value={
            "jobDefinitions": [
                {"containerProperties": {"image": IMAGE}},
                {"containerProperties": {"image": stale}},
            ]
        }
    )

    async def labels(url):
        carries = IMAGE.rpartition("@")[2].split(":")[1][:8] in url
        pin = SAME_PIN if carries else WORKER_PIN
        return json.dumps({"config": {"Labels": _image_labels(pin)}}).encode()

    _install_resolver(monkeypatch, _resolver(labels))

    assert await runner.verified_contract_images(_contract_for(SAME_PIN)) == []


async def test_verified_contract_images_refuse_a_missing_definition(
    tmp_path, monkeypatch
) -> None:
    """A definition Batch does not return is unknown, so nothing is verified."""
    runner = _ensure_ready_runner(tmp_path)
    runner.clients.call = AsyncMock(
        return_value={"jobDefinitions": [{"containerProperties": {"image": IMAGE}}]}
    )

    async def matching(url):
        return json.dumps({"config": {"Labels": _image_labels(SAME_PIN)}}).encode()

    _install_resolver(monkeypatch, _resolver(matching))

    assert await runner.verified_contract_images(_contract_for(SAME_PIN)) == []
