"""233c: the readiness-only `runner_image_behind_contract` surfacing in
`_gcpbatch_reasons`/`_awsbatch_reasons` -- unit-tested against duck-typed
`Services` stand-ins, no HTTP client or database needed.

233c-2: the same reason gets a rebuild-status note appended
(`_annotate_contract_reason`); `build_status_note` itself is DB-backed and
tested separately in `test_runner_image_builds.py` -- here it is monkeypatched
so this file keeps needing no database.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ge_api.services.run_group_lanes import _awsbatch_reasons, _gcpbatch_reasons

_FAKE_SESSION = object()  # never touched once build_status_note is monkeypatched


def _gcp_services(
    runner: object | None, *, beast_build_enabled: bool = True
) -> SimpleNamespace:
    settings = SimpleNamespace(
        storage=SimpleNamespace(backend=None, bucket=None, project=None),
        gcpbatch=SimpleNamespace(project="proj", region="us-east1"),
        runner_image_beast_build_enabled=beast_build_enabled,
    )
    return SimpleNamespace(settings=settings, runner_for=lambda env: runner)


class _FakeGcpRunner:
    def __init__(self, reason: str | None) -> None:
        self.reason = reason
        self.calls = 0

    async def contract_reason(self) -> str | None:
        self.calls += 1
        return self.reason


class _FakeAwsRunner:
    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        self.calls = 0

    async def contract_reasons(self) -> list[str]:
        self.calls += 1
        return self.reasons


@pytest.fixture(autouse=True)
def _fake_runner_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_gcpbatch_reasons`/`_awsbatch_reasons` gate the live check on
    `isinstance(runner, <RealRunner>)`; point that name at the fake here."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.GcpBatchRunner", _FakeGcpRunner
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.AwsBatchRunner", _FakeAwsRunner
    )
    # 233c-2: a fixed digest and a no-news note by default -- individual
    # tests override `build_status_note` to check the annotation itself.
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.worker_runner_contract_digest",
        lambda: "deadbeef",
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.build_status_note",
        _async_return(None),
    )


def _async_return(value: object):
    async def _inner(*_args: object, **_kwargs: object) -> object:
        return value

    return _inner


async def test_gcpbatch_reasons_surfaces_a_live_contract_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    runner = _FakeGcpRunner("runner_image_behind_contract: x")
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["runner_image_behind_contract: x"]
    assert runner.calls == 1


async def test_gcpbatch_reasons_is_unchanged_when_the_contract_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    runner = _FakeGcpRunner(None)
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == []
    assert runner.calls == 1


async def test_gcpbatch_reasons_skips_the_live_check_when_settings_already_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """233c adjustment 1: a readiness poll must not add a registry call to a
    lane that settings already refuse."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons",
        lambda *a, **k: ["GE_GCPBATCH__PROJECT is unset"],
    )
    runner = _FakeGcpRunner("should never be read")
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["GE_GCPBATCH__PROJECT is unset"]
    assert runner.calls == 0


async def test_gcpbatch_reasons_tolerates_no_runner_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    services = _gcp_services(None)

    assert await _gcpbatch_reasons(services, _FAKE_SESSION) == []


def _aws_services(
    runner: object | None,
    *,
    missing: list[str] | None = None,
    beast_build_enabled: bool = True,
) -> SimpleNamespace:
    settings = SimpleNamespace(
        awsbatch=SimpleNamespace(missing=lambda: missing or []),
        runner_image_beast_build_enabled=beast_build_enabled,
    )
    return SimpleNamespace(settings=settings, runner_for=lambda env: runner)


async def test_awsbatch_reasons_surfaces_live_contract_mismatches() -> None:
    runner = _FakeAwsRunner(
        ["runner_image_behind_contract: a", "runner_image_behind_contract: b"]
    )
    services = _aws_services(runner)

    reasons = await _awsbatch_reasons(services, _FAKE_SESSION)

    assert reasons == [
        "runner_image_behind_contract: a",
        "runner_image_behind_contract: b",
    ]
    assert runner.calls == 1


async def test_awsbatch_reasons_skips_the_live_check_when_settings_already_refuse() -> (
    None
):
    runner = _FakeAwsRunner(["should never be read"])
    services = _aws_services(runner, missing=["GE_AWSBATCH__ENABLED is false"])

    reasons = await _awsbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["GE_AWSBATCH__ENABLED is false"]
    assert runner.calls == 0


async def test_awsbatch_reasons_tolerates_no_runner_registered() -> None:
    services = _aws_services(None)

    assert await _awsbatch_reasons(services, _FAKE_SESSION) == []


async def test_gcpbatch_reasons_names_the_missing_publish_when_beast_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """426: with the beast fallback off, the reason names CI instead of a
    rebuild -- `build_status_note` (DB-backed) must not even be consulted."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.build_status_note",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")),
    )
    runner = _FakeGcpRunner("runner_image_behind_contract: x")
    services = _gcp_services(runner, beast_build_enabled=False)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == [
        "runner_image_behind_contract: x (CI publishes this image on merge to "
        "main when its inputs change; no automatic rebuild is queued)"
    ]


async def test_awsbatch_reasons_names_the_missing_publish_when_beast_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.build_status_note",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")),
    )
    runner = _FakeAwsRunner(["runner_image_behind_contract: a"])
    services = _aws_services(runner, beast_build_enabled=False)

    reasons = await _awsbatch_reasons(services, _FAKE_SESSION)

    assert reasons == [
        "runner_image_behind_contract: a (CI publishes this image on merge to "
        "main when its inputs change; no automatic rebuild is queued)"
    ]


async def test_gcpbatch_reasons_appends_the_rebuild_status_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """233c-2 review adjustment 1: a pending/running or last-failed build for
    the worker's own digest is named in the readiness reason."""
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.build_status_note",
        _async_return(" (rebuild in progress since 2026-09-09T00:00:00+00:00)"),
    )
    runner = _FakeGcpRunner("runner_image_behind_contract: x")
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == [
        "runner_image_behind_contract: x "
        "(rebuild in progress since 2026-09-09T00:00:00+00:00)"
    ]


async def test_gcpbatch_reasons_leaves_unrelated_reasons_unannotated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a `runner_image_behind_contract` reason is annotated -- a plain
    settings refusal never reaches `build_status_note`."""
    called = False

    async def _fail_if_called(*_a: object, **_k: object) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons",
        lambda *a, **k: ["GE_GCPBATCH__PROJECT is unset"],
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.build_status_note", _fail_if_called
    )
    services = _gcp_services(_FakeGcpRunner("should never be read"))

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["GE_GCPBATCH__PROJECT is unset"]
    assert called is False


async def test_gcpbatch_reasons_tolerates_a_raising_build_status_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """233c-2 review finding 8: red before -- a DB error inside
    `build_status_note` would otherwise 500 the whole readiness endpoint."""

    async def _raise(*_a: object, **_k: object) -> str | None:
        raise RuntimeError("connection reset")

    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.preflight_reasons", lambda *a, **k: []
    )
    monkeypatch.setattr("ge_api.services.run_group_lanes.build_status_note", _raise)
    runner = _FakeGcpRunner("runner_image_behind_contract: x")
    services = _gcp_services(runner)

    reasons = await _gcpbatch_reasons(services, _FAKE_SESSION)

    assert reasons == ["runner_image_behind_contract: x"]


async def test_reset_if_rebuilt_uses_equality_so_clock_skew_cannot_hide_a_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4: an older-looking finished_at (skewed worker clock) still resets once."""
    from datetime import UTC, datetime, timedelta

    from ge_api.services import run_group_lanes as lanes

    class _Runner:
        resets = 0
        contract_cache_marker = None

        def reset_contract_cache(self) -> None:
            self.resets += 1

    runner = _Runner()
    monkeypatch.setattr(lanes, "worker_runner_contract_digest", lambda: "d1")
    finished = datetime.now(UTC) - timedelta(hours=5)  # "older" than any local reset

    async def latest(session, digest, provider="gcpbatch"):  # noqa: ANN001
        return finished

    monkeypatch.setattr(lanes, "latest_succeeded_finished_at", latest)
    await lanes._reset_if_rebuilt(runner, session=None)  # type: ignore[arg-type]
    await lanes._reset_if_rebuilt(runner, session=None)  # type: ignore[arg-type]
    assert runner.resets == 1
    assert runner.contract_cache_marker == finished


async def test_reset_if_rebuilt_clears_gcp_cache_without_adopting_when_ci_managed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """426 (Codex r1, CodeRabbit): the configured GCP tag is never replaced by
    a recorded digest, but a newly recorded build clears the cached verdict once."""
    from datetime import UTC, datetime

    from ge_api.services import run_group_lanes as lanes

    finished = datetime.now(UTC)

    class _Runner:
        resets = 0
        contract_cache_marker = None

        def reset_contract_cache(self) -> None:
            self.resets += 1

        def adopt_runner_image(self, reference: str) -> None:
            raise AssertionError("a CI-managed GCP lane must not adopt a digest")

    async def latest(session, digest, provider="gcpbatch"):  # noqa: ANN001
        return SimpleNamespace(
            pushed_digest="ref@sha256:" + "c" * 64, finished_at=finished
        )

    async def latest_at(session, digest, provider="gcpbatch"):  # noqa: ANN001
        return finished

    runner = _Runner()
    monkeypatch.setattr(lanes, "worker_runner_contract_digest", lambda: "d1")
    monkeypatch.setattr(lanes, "latest_succeeded_build", latest)
    monkeypatch.setattr(lanes, "latest_succeeded_finished_at", latest_at)
    services = _gcp_services(runner, beast_build_enabled=False)
    for _ in range(2):
        await lanes._reset_if_rebuilt(
            runner,  # type: ignore[arg-type]
            session=_FAKE_SESSION,  # type: ignore[arg-type]
            services=services,  # type: ignore[arg-type]
        )
    assert runner.resets == 1
    assert runner.contract_cache_marker == finished


async def test_reset_if_rebuilt_still_adopts_a_ci_published_aws_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """426 (Codex r2): red before -- the CI-managed early return also skipped
    AWS, whose pinned region image only moves by adopting a recorded build."""
    from datetime import UTC, datetime

    from ge_api.services import run_group_lanes as lanes

    published = "us-east1-docker.pkg.dev/proj/ge/aws-batch-runner@sha256:" + "c" * 64
    finished = datetime.now(UTC)

    class _Runner:
        contract_cache_marker = None
        adopted: list[str] = []

        def adopt_runner_image(self, reference: str) -> None:
            self.adopted.append(reference)

    async def latest(session, digest, provider="gcpbatch"):  # noqa: ANN001
        return SimpleNamespace(pushed_digest=published, finished_at=finished)

    async def latest_at(session, digest, provider="gcpbatch"):  # noqa: ANN001
        return finished

    runner = _Runner()
    monkeypatch.setattr(lanes, "worker_runner_contract_digest", lambda: "d1")
    monkeypatch.setattr(lanes, "latest_succeeded_build", latest)
    monkeypatch.setattr(lanes, "latest_succeeded_finished_at", latest_at)
    monkeypatch.setattr(
        lanes, "runner_image_reference", lambda settings, provider: published
    )
    await lanes._reset_if_rebuilt(
        runner,  # type: ignore[arg-type]
        session=_FAKE_SESSION,  # type: ignore[arg-type]
        services=_gcp_services(runner, beast_build_enabled=False),  # type: ignore[arg-type]
        provider="awsbatch",
    )
    assert runner.adopted == [published]
