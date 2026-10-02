import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ge_core.aws_batch.image_schema import read_runner_image_labels
from ge_core.gcp_batch.manifest import BUILT_AT_LABEL, SOURCE_COMMIT_LABEL
from ge_core.gcp_batch.registry import RegistryImageResolver
from ge_core.runner_contract import (
    BOOTSTRAP_LABEL,
    HARBOR_COMMIT_LABEL,
    RECIPE_LABEL,
    REQUIREMENTS_LABEL,
    bootstrap_ingredient,
    contract_digest,
    harbor_commit_ingredient,
    recipe_ingredient,
    requirements_ingredient,
)
from ge_core.runner_images import expected_entrypoint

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

#: Fake images carry the ingredient labels the Dockerfile bakes; a distinct
#: Harbor commit per fixture gives each image its own contract.
IMAGE_PIN, WORKER_PIN, SAME_PIN, EAST_PIN = "1" * 40, "2" * 40, "3" * 40, "4" * 40
REQUIREMENTS, BOOTSTRAP = "r" * 16, "b" * 16


def _image_labels(harbor_commit: str) -> dict[str, str]:
    return {
        HARBOR_COMMIT_LABEL: harbor_commit,
        REQUIREMENTS_LABEL: REQUIREMENTS,
        BOOTSTRAP_LABEL: BOOTSTRAP,
    }


def _contract_for(harbor_commit: str) -> str:
    return contract_digest(
        harbor_commit=harbor_commit, requirements=REQUIREMENTS, bootstrap=BOOTSTRAP
    )


def _current(**labels: object) -> dict[str, object]:
    """An image built from this checkout, plus `labels`: this worker's contract."""
    requirements = requirements_ingredient()
    assert requirements is not None
    return {
        HARBOR_COMMIT_LABEL: harbor_commit_ingredient(),
        REQUIREMENTS_LABEL: requirements,
        BOOTSTRAP_LABEL: bootstrap_ingredient(),
        RECIPE_LABEL: recipe_ingredient(),
        **labels,
    }


def _runner_config(labels):
    """Serve production-shaped AWS bootstrap metadata beside the test labels."""
    return {"config": {"Labels": labels, "Entrypoint": expected_entrypoint("awsbatch")}}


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
    """An `AwsBatchRunner` wired for `ensure_ready()`, label read unmocked."""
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


async def test_a_null_config_blob_is_treated_as_unreadable():
    """233a review round 2 finding 2: a decoded top-level config that is not
    an object (here: JSON `null`) must fail open, not raise AttributeError."""

    async def fetch(url):
        return b"null"

    labels = await read_runner_image_labels(_resolver(fetch), IMAGE)
    assert labels is None


async def test_a_null_nested_config_is_treated_as_no_labels():
    """233a review round 2 finding 2: `"config": null` must yield an empty
    label set, not raise AttributeError calling .get() on None."""

    async def fetch(url):
        return json.dumps({"config": None}).encode()

    labels = await read_runner_image_labels(_resolver(fetch), IMAGE)
    assert labels == {}


async def test_ensure_ready_continues_past_a_null_config_blob(tmp_path, monkeypatch):
    runner = _ensure_ready_runner(tmp_path)
    _install_resolver(monkeypatch, _resolver(AsyncMock(return_value=b"null")))
    await runner.ensure_ready()
    assert runner.runner_image_info == {}


async def test_ensure_ready_refuses_a_mismatched_runner_image(tmp_path, monkeypatch):
    """`ensure_ready()` refuses a runner image built for another toolchain
    before any job launches, the way the GCP lane does."""
    runner = _ensure_ready_runner(tmp_path)
    read = []

    async def fake_read(images, image):
        read.append(image)
        return _current(**{REQUIREMENTS_LABEL: "0" * 16})

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels", fake_read
    )
    with pytest.raises(ValueError, match="runner_image_behind_contract"):
        await runner.ensure_ready()
    assert read == [IMAGE]


async def test_ensure_ready_refuses_an_image_that_still_bakes_code(
    tmp_path, monkeypatch
):
    """An image with no toolchain labels would run its own baked code and
    ignore the wheels the worker ships."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels",
        AsyncMock(return_value={"ge.manifest_schema": "2d1b4e740f99fb6f"}),
    )
    with pytest.raises(ValueError, match="predates per-job runner code"):
        await runner.ensure_ready()


async def test_an_unreadable_registry_does_not_skip_the_next_contract_check(
    tmp_path, monkeypatch
):
    """A registry outage fails open for that call only; the next
    `ensure_ready()` still refuses an image built for another toolchain."""
    runner = _ensure_ready_runner(tmp_path)
    replies = iter([None, _current(**{REQUIREMENTS_LABEL: "0" * 16})])

    async def fake_read(images, image):
        return next(replies)

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels", fake_read
    )
    await runner.ensure_ready()
    with pytest.raises(ValueError, match="runner_image_behind_contract"):
        await runner.ensure_ready()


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
    """233a: labels are read into `runner_image_info`; provenance alone is
    never a refusal."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels",
        AsyncMock(
            return_value=_current(
                **{SOURCE_COMMIT_LABEL: "abc1234", BUILT_AT_LABEL: "t"}
            )
        ),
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
    assert entry["contract_mismatch"] is None


async def test_ensure_ready_warns_but_still_succeeds_on_a_non_ancestor_commit(
    tmp_path, monkeypatch, caplog
):
    """233a rescope: a non-ancestor image only warns, never refuses."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels",
        AsyncMock(return_value=_current(**{SOURCE_COMMIT_LABEL: "bbbbbbb"})),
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
    """233a: an unreadable image records no provenance and warns nothing."""
    runner = _ensure_ready_runner(tmp_path)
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
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels",
        AsyncMock(return_value=_current(**{SOURCE_COMMIT_LABEL: malformed_commit})),
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )

    await runner.ensure_ready()  # must not raise

    assert runner.runner_image_info["us-east-2"]["source_commit"] is None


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
                json=_runner_config(_current(**{SOURCE_COMMIT_LABEL: "abc1234"})),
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
    read = []

    async def fake_read(images, image):
        read.append(image)
        commit = "3333333" if image == IMAGE_B else "abc1234"
        return _current(**{SOURCE_COMMIT_LABEL: commit})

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
    assert read == [IMAGE, IMAGE_B]


async def test_ensure_ready_shares_one_fetch_for_regions_pinning_the_same_digest(
    tmp_path, monkeypatch
):
    """233a review finding 4: identical digests across regions share one
    fetch instead of one per region."""
    runner = _runner(
        tmp_path,
        [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_SAME_DIGEST_AS_A)],
    )
    read = []

    async def fake_read(images, image):
        read.append(image)
        return _current(**{SOURCE_COMMIT_LABEL: "abc1234"})

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels", fake_read
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.build_info.worker_source_commit",
        lambda: "abc1234",
    )

    await runner.ensure_ready()

    assert read == [IMAGE]  # us-west-2 shares us-east-2's (home) fetched labels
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
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels",
        AsyncMock(return_value=_current(**{SOURCE_COMMIT_LABEL: "bbbbbbb"})),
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
    stale image must refuse readiness too, naming that region's image."""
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

    async def fake_read(images, image):
        if image == stale_image:
            return _current(**{HARBOR_COMMIT_LABEL: IMAGE_PIN})
        return _current()

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels", fake_read
    )
    with pytest.raises(ValueError, match="runner_image_behind_contract") as excinfo:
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

    read = []

    async def fake_read(images, image):
        read.append(image)
        return _current()

    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.read_runner_image_labels", fake_read
    )
    await runner.ensure_ready()
    assert read == [east_image]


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
        return json.dumps(_runner_config(_image_labels(IMAGE_PIN))).encode()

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
        return json.dumps(_runner_config(_image_labels(SAME_PIN))).encode()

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
        if request.method == "HEAD":
            assert "/manifests/toolchain-" in path
            return httpx.Response(404)
        if "/blobs/" in path:
            for image, digest in config_digest_by_image.items():
                if digest.rpartition(":")[2] in path:
                    return httpx.Response(
                        200, json=_runner_config(labels_by_image[image])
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
    """233c: an unknown worker contract means no reason, but it is visible in
    the log at INFO -- never a WARNING."""
    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: None,
    )

    async def fetch(url):
        return json.dumps(_runner_config(_image_labels(IMAGE_PIN))).encode()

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
        return json.dumps(_runner_config(_image_labels(IMAGE_PIN))).encode()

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
        if request.method == "HEAD":
            return httpx.Response(404)
        if "/blobs/" in path:
            calls["blob"] += 1
            return httpx.Response(
                200,
                json=_runner_config(_image_labels(IMAGE_PIN)),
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


async def test_contract_reasons_refresh_bypasses_cached_ready_result(
    tmp_path, monkeypatch
) -> None:
    """Preparation reprobes changed image labels before the readiness TTL expires."""
    monkeypatch.setattr("ge_core.adapters.aws_batch_runner._monotonic", lambda: 1000.0)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(WORKER_PIN),
    )
    runner = _ensure_ready_runner(tmp_path)
    labels = {"current": _image_labels(WORKER_PIN)}
    reads = []

    async def respond(request):
        """Serve current labels and refuse any unpublished compatible tag."""
        if request.method == "HEAD":
            if "toolchain-" in request.url.path:
                return httpx.Response(404)
            return httpx.Response(
                200, headers={"Docker-Content-Digest": IMAGE.split("@", 1)[1]}
            )
        if "/blobs/" in request.url.path:
            reads.append(str(request.url))
            return httpx.Response(200, json=_runner_config(labels["current"]))
        return httpx.Response(200, json={"config": {"digest": "sha256:" + "b" * 64}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(
            "ge_core.adapters.aws_batch_runner.RegistryImageResolver",
            lambda **kwargs: RegistryImageResolver(
                token=AsyncMock(return_value="puller"), http=http
            ),
        )
        assert await runner.contract_reasons() == []
        labels["current"] = _image_labels(IMAGE_PIN)

        assert await runner.contract_reasons() == []
        assert len(reads) == 1
        reasons = await runner.contract_reasons(refresh=True)
        assert len(reasons) == 1 and "runner_image_behind_contract" in reasons[0]
        assert len(reads) == 2
        assert await runner.contract_reasons() == reasons
        assert len(reads) == 2


async def test_an_image_that_still_bakes_code_is_a_readiness_reason(
    tmp_path, monkeypatch
):
    runner = _ensure_ready_runner(tmp_path)
    _install_resolver(
        monkeypatch,
        _resolver(
            AsyncMock(
                return_value=json.dumps(
                    _runner_config({"ge.manifest_schema": "old-schema"})
                ).encode()
            )
        ),
    )
    reasons = await runner.contract_reasons()
    assert len(reasons) == 1
    assert reasons[0].startswith("runner_image_behind_contract:")
    assert "predates per-job runner code" in reasons[0]


@pytest.mark.parametrize(
    "disabled_image",
    ["", IMAGE_B, IMAGE.replace("a" * 64, "b" * 64)],
    ids=["empty", "different-repository", "same-repository"],
)
def test_runner_image_reference_uses_enabled_original_images(tmp_path, disabled_image):
    """Disabled estates do not affect preparation or its identity after adoption."""
    disabled = _region("us-west-2", disabled_image).model_copy(
        update={"enabled": False}
    )
    runner = _runner(tmp_path, [disabled, _region("us-east-2", IMAGE)])

    assert runner.settings.missing() == []
    assert runner.runner_image_reference == IMAGE

    adopted = IMAGE.replace("a" * 64, "c" * 64)
    runner.adopt_runner_image(adopted)

    assert runner.regions["us-east-2"].runner_image == adopted
    assert runner.runner_image_reference == IMAGE


def test_runner_image_reference_refuses_different_enabled_repositories(tmp_path):
    """Every enabled estate must still share the preparation repository."""
    runner = _runner(
        tmp_path, [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_B)]
    )

    with pytest.raises(ValueError, match="must share a runner image repository"):
        _ = runner.runner_image_reference


@pytest.mark.parametrize("published", [True, False])
@pytest.mark.parametrize("trusted", [True, False])
async def test_aws_regions_adopt_only_a_verified_provider_publication(
    tmp_path, monkeypatch, published, trusted
):
    """Regions adopt verified images while retaining their configured authority."""
    from ge_core.runner_contract import image_contract_digest
    from ge_core.runner_images import expected_entrypoint

    old = "us-east1-docker.pkg.dev/proj/ge/runner@sha256:" + "a" * 64
    new = old.rsplit("@", 1)[0] + "@sha256:" + "b" * 64
    labels = _current()
    contract = image_contract_digest(labels)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: contract,
    )
    images = SimpleNamespace(
        digest_for=AsyncMock(return_value=new),
        labels_for=AsyncMock(return_value=labels),
        entrypoint_for=AsyncMock(
            side_effect=lambda ref: expected_entrypoint(
                "awsbatch" if published and ref == new else "gcpbatch"
            )
        ),
    )
    runner = _runner(tmp_path, [_region("us-east-2", old), _region("us-west-2", old)])
    runner.publication_verifier = AsyncMock(return_value=trusted)
    await runner._adopt_publications(images)
    assert {r.runner_image for r in runner.regions.values()} == {
        new if published and trusted else old
    }
    assert runner.runner_image_reference == old
    assert bool(runner._provider_reasons) is not (published and trusted)
    images.digest_for.assert_awaited_once()


@pytest.mark.parametrize("fault", ["labels", "provider"])
async def test_fresh_probe_holds_on_selected_metadata_fault(
    tmp_path, monkeypatch, fault
):
    """Fresh preparation never accepts unreadable selected image metadata."""
    from ge_core.gcp_batch.registry import ImageResolveError
    from ge_core.runner_images import expected_entrypoint

    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )
    images = SimpleNamespace(
        digest_for=AsyncMock(return_value=IMAGE),
        labels_for=AsyncMock(return_value=_image_labels(SAME_PIN)),
        entrypoint_for=AsyncMock(return_value=expected_entrypoint("awsbatch")),
    )
    images.fresh_digest_for = images.digest_for
    _install_resolver(monkeypatch, images)
    assert await runner.contract_reasons() == []
    target = images.labels_for if fault == "labels" else images.entrypoint_for
    target.side_effect = ImageResolveError(f"{fault} registry config unavailable")
    assert await runner.contract_reasons() == []
    reasons = await runner.contract_reasons(refresh=True)
    assert len(reasons) == 1 and reasons[0].startswith("awsbatch_probe_failed:")
    assert await runner.contract_reasons() == reasons
    ordinary = _ensure_ready_runner(tmp_path / "ordinary")
    assert await ordinary.contract_reasons() == []
    await ordinary.ensure_ready()


async def test_fresh_probe_holds_on_registry_token_fault(tmp_path, monkeypatch):
    """A registry token refresh failure holds preparation."""
    from google.auth.exceptions import RefreshError

    runner = _ensure_ready_runner(tmp_path)
    runner._token_source = AsyncMock(side_effect=RefreshError("token unavailable"))
    assert await runner.contract_reasons() == []
    reasons = await runner.contract_reasons(refresh=True)
    assert len(reasons) == 1 and reasons[0].startswith("awsbatch_probe_failed:")


async def test_fresh_probe_requires_every_enabled_distinct_digest(
    tmp_path, monkeypatch
):
    """One unreadable enabled digest prevents a fresh green result across regions."""
    from ge_core.gcp_batch.registry import ImageResolveError
    from ge_core.runner_images import expected_entrypoint

    disabled = _region("us-west-1", IMAGE.replace("a" * 64, "e" * 64)).model_copy(
        update={"enabled": False}
    )
    runner = _runner(
        tmp_path, [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_B), disabled]
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )

    async def labels(reference):
        """The second enabled image is unreadable; disabled images are never probed."""
        assert reference in {IMAGE, IMAGE_B}
        if reference == IMAGE_B:
            raise ImageResolveError("second region metadata unavailable")
        return _image_labels(SAME_PIN)

    images = SimpleNamespace(
        digest_for=AsyncMock(side_effect=lambda ref: ref),
        labels_for=AsyncMock(side_effect=labels),
        entrypoint_for=AsyncMock(return_value=expected_entrypoint("awsbatch")),
    )
    images.fresh_digest_for = images.digest_for
    _install_resolver(monkeypatch, images)
    reasons = await runner.contract_reasons(refresh=True)
    assert len(reasons) == 1 and reasons[0].startswith("awsbatch_probe_failed:")
    assert [call.args[0] for call in images.labels_for.await_args_list] == [
        IMAGE,
        IMAGE_B,
    ]


@pytest.mark.parametrize("fault", ["tag", "labels", "provider"])
async def test_fresh_probe_holds_on_replacement_metadata_fault(
    tmp_path, monkeypatch, fault
):
    """A replacement publication cannot hide unreadable tag or candidate metadata."""
    from ge_core.gcp_batch.registry import ImageResolveError
    from ge_core.runner_images import expected_entrypoint

    runner = _ensure_ready_runner(tmp_path)
    candidate = IMAGE.replace("a" * 64, "b" * 64)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )

    async def resolve(reference):
        """Resolve selected pins while exposing a contract tag transport failure."""
        if ":toolchain-" in reference:
            if fault == "tag":
                raise ImageResolveError("publication tag unavailable")
            return candidate
        return reference

    async def labels(reference):
        """Read old image labels while requiring available candidate labels."""
        if reference == candidate and fault == "labels":
            raise ImageResolveError("candidate labels unavailable")
        return _image_labels(IMAGE_PIN if reference == IMAGE else SAME_PIN)

    async def entrypoint(reference):
        """Require available candidate provider metadata."""
        if reference == candidate and fault == "provider":
            raise ImageResolveError("candidate provider unavailable")
        return expected_entrypoint("awsbatch")

    images = SimpleNamespace(
        digest_for=AsyncMock(side_effect=resolve),
        labels_for=AsyncMock(side_effect=labels),
        entrypoint_for=AsyncMock(side_effect=entrypoint),
    )
    runner.publication_verifier = AsyncMock(return_value=True)
    _install_resolver(monkeypatch, images)
    reasons = await runner.contract_reasons(refresh=True)
    assert len(reasons) == 1 and reasons[0].startswith("awsbatch_probe_failed:")
    assert runner.regions["us-east-2"].runner_image == IMAGE


@pytest.mark.parametrize("adopted", [False, True])
async def test_fresh_probe_revalidates_selected_digest_availability(
    tmp_path, monkeypatch, adopted
):
    """A cached immutable config cannot hide a deleted configured or adopted digest."""
    from ge_core.runner_images import expected_entrypoint

    runner = _ensure_ready_runner(tmp_path)
    selected = IMAGE.replace("a" * 64, "b" * 64) if adopted else IMAGE
    if adopted:
        runner.adopt_runner_image(selected)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )
    missing = [False]
    requests = []

    async def respond(request):
        """Keep a cached config readable while deleting its immutable manifest."""
        requests.append((request.method, request.url.path))
        if request.method == "HEAD":
            if "toolchain-" in request.url.path or missing[0]:
                return httpx.Response(404)
            return httpx.Response(
                200, headers={"Docker-Content-Digest": selected.split("@", 1)[1]}
            )
        if "/blobs/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "config": {
                        "Labels": _image_labels(SAME_PIN),
                        "Entrypoint": expected_entrypoint("awsbatch"),
                    }
                },
            )
        return httpx.Response(200, json={"config": {"digest": "sha256:" + "c" * 64}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        images = RegistryImageResolver(
            token=AsyncMock(return_value="puller"), http=http
        )
        _install_resolver(monkeypatch, images)
        assert await runner.contract_reasons() == []
        missing[0] = True
        assert await runner.contract_reasons() == []
        reasons = await runner.contract_reasons(refresh=True)
    assert len(reasons) == 1 and reasons[0].startswith("runner_image_missing:")
    assert (
        "HEAD",
        "/v2/general-envs-poc-20260824/ge/runner-us-east-2/manifests/"
        + selected.split("@", 1)[1],
    ) in requests


async def test_fresh_probe_missing_provider_metadata_is_repairable(
    tmp_path, monkeypatch
):
    """A vanished image stays repairable even with an unknown worker contract."""
    from ge_core.gcp_batch.registry import ImageMissingError
    from ge_core.runner_images import repairable

    runner = _ensure_ready_runner(tmp_path)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest", lambda: None
    )
    images = SimpleNamespace(
        digest_for=AsyncMock(return_value=IMAGE),
        labels_for=AsyncMock(return_value=_image_labels(SAME_PIN)),
        entrypoint_for=AsyncMock(side_effect=ImageMissingError("manifest disappeared")),
    )
    images.fresh_digest_for = images.digest_for
    _install_resolver(monkeypatch, images)
    reasons = await runner.contract_reasons(refresh=True)
    assert reasons == [f"runner_image_missing: {IMAGE}"]
    assert repairable(reasons)


async def test_fresh_probe_adopts_a_readable_verified_replacement(
    tmp_path, monkeypatch
):
    """Fresh probes release the hold when a verified replacement is available."""
    from ge_core.runner_images import expected_entrypoint

    runner = _ensure_ready_runner(tmp_path)
    candidate = IMAGE.replace("a" * 64, "b" * 64)
    contract = _contract_for(SAME_PIN)
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: contract,
    )

    async def resolve(reference):
        """Resolve the publication tag and verify each selected immutable reference."""
        return candidate if ":toolchain-" in reference else reference

    images = SimpleNamespace(
        digest_for=AsyncMock(side_effect=resolve),
        fresh_digest_for=AsyncMock(side_effect=resolve),
        labels_for=AsyncMock(
            side_effect=lambda ref: _image_labels(
                IMAGE_PIN if ref == IMAGE else SAME_PIN
            )
        ),
        entrypoint_for=AsyncMock(return_value=expected_entrypoint("awsbatch")),
    )
    runner.publication_verifier = AsyncMock(return_value=True)
    _install_resolver(monkeypatch, images)
    assert await runner.contract_reasons(refresh=True) == []
    assert runner.regions["us-east-2"].runner_image == candidate
    assert [call.args[0] for call in images.fresh_digest_for.await_args_list] == [
        IMAGE,
        IMAGE.split("@", 1)[0] + f":toolchain-{contract}-awsbatch",
        candidate,
    ]


@pytest.mark.parametrize("refusal", ["missing", "foreign"])
async def test_fresh_probe_retains_its_refusals_during_an_interleaved_probe(
    tmp_path, monkeypatch, refusal
):
    """A concurrent green probe cannot erase another pass's recorded image refusal."""
    from ge_core.gcp_batch.registry import ImageMissingError
    from ge_core.runner_images import expected_entrypoint

    runner = _runner(
        tmp_path, [_region("us-east-2", IMAGE), _region("us-west-2", IMAGE_B)]
    )
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: None if refusal == "missing" else _contract_for(SAME_PIN),
    )
    blocked = asyncio.Event()
    release = asyncio.Event()

    def resolver(first):
        """The first pass pauses after recording its first region's refusal."""

        async def resolve(reference):
            """No replacement exists, and the first missing pin is absent."""
            if ":toolchain-" in reference or (
                first and refusal == "missing" and reference == IMAGE
            ):
                raise ImageMissingError("manifest absent")
            return reference

        async def labels(reference):
            """Delay the first pass's second image while another probe completes."""
            if first and reference == IMAGE_B:
                blocked.set()
                await release.wait()
            return _image_labels(SAME_PIN)

        async def entrypoint(reference):
            """Only the first pass observes a foreign first-region provider."""
            foreign = first and refusal == "foreign" and reference == IMAGE
            return expected_entrypoint("gcpbatch" if foreign else "awsbatch")

        return SimpleNamespace(
            digest_for=resolve,
            fresh_digest_for=resolve,
            labels_for=labels,
            entrypoint_for=entrypoint,
        )

    resolvers = iter([resolver(True), resolver(False)])
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.RegistryImageResolver",
        lambda **kwargs: next(resolvers),
    )
    first = asyncio.create_task(runner.contract_reasons(refresh=True))
    await asyncio.wait_for(blocked.wait(), timeout=5)
    try:
        assert await runner.contract_reasons(refresh=True) == []
    finally:
        release.set()
    reasons = await first
    expected = (
        "runner_image_missing:"
        if refusal == "missing"
        else "runner_image_wrong_provider:"
    )
    assert len(reasons) == 1 and reasons[0].startswith(expected)


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize(
    "command", ["missing", "empty", "custom", "wrapper", "direct", "extra", "exact"]
)
async def test_aws_contract_gate_requires_the_exact_bootstrap(
    tmp_path, monkeypatch, refresh, command
):
    """Configured AWS images use the same exact bootstrap policy as publications."""
    from ge_core.runner_contract import image_contract_digest
    from ge_core.runner_images import expected_entrypoint

    runner = _ensure_ready_runner(tmp_path)
    labels = _current()
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: image_contract_digest(labels),
    )
    expected = expected_entrypoint("awsbatch")
    images = SimpleNamespace(
        digest_for=AsyncMock(return_value=IMAGE),
        labels_for=AsyncMock(return_value=labels),
        entrypoint_for=AsyncMock(
            return_value={
                "missing": None,
                "empty": [],
                "custom": ["/custom-entrypoint"],
                "wrapper": ["/custom-wrapper", *expected],
                "direct": ["python", "-m", expected[-1]],
                "extra": [*expected, "--custom-argument"],
                "exact": expected,
            }[command]
        ),
    )
    images.fresh_digest_for = images.digest_for
    _install_resolver(monkeypatch, images)
    reasons = await runner.contract_reasons(refresh=refresh)
    if command == "exact":
        assert reasons == []
    else:
        assert len(reasons) == 1 and reasons[0].startswith(
            "runner_image_wrong_provider:"
        )


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("reference_kind", ["pin", "tag"])
async def test_aws_fresh_probe_requires_fresh_resolution_capability(
    tmp_path, monkeypatch, refresh, reference_kind
):
    """Compatible metadata and publication trust cannot replace a fresh resolver."""
    reference = IMAGE if reference_kind == "pin" else IMAGE.split("@", 1)[0] + ":main"
    runner = _runner(tmp_path, [_region("us-east-2", reference)])
    monkeypatch.setattr(
        "ge_core.adapters.aws_batch_runner.worker_runner_contract_digest",
        lambda: _contract_for(SAME_PIN),
    )
    images = SimpleNamespace(
        digest_for=AsyncMock(return_value=IMAGE),
        labels_for=AsyncMock(return_value=_image_labels(SAME_PIN)),
        entrypoint_for=AsyncMock(return_value=expected_entrypoint("awsbatch")),
    )
    runner.publication_verifier = AsyncMock(return_value=True)
    _install_resolver(monkeypatch, images)
    reasons = await runner.contract_reasons(refresh=refresh)
    if refresh:
        assert len(reasons) == 1 and reasons[0].startswith("awsbatch_probe_failed:")
        images.labels_for.assert_not_awaited()
    else:
        assert reasons == []
    images.digest_for.assert_not_awaited()
    runner.publication_verifier.assert_not_awaited()
