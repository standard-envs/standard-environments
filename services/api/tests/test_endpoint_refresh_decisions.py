"""Mocked catalog merge and gateway registration decisions in refresh_endpoint."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest
from endpoint_reads_support import MemoryStore
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.services import endpoints
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.self_hosted_probe import ProbedModel, ProbeResult, ProbeTarget
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    ServerKind,
    gateway_alias,
)

NOW = datetime(2026, 12, 8, 9, tzinfo=UTC)
BEFORE = NOW - timedelta(hours=2)
ENDPOINT_ID = UUID("12345678-0000-4000-8000-000000000001")
URL = "https://models.example.invalid"
TARGET = ProbeTarget(URL, "192.0.2.10", "synthetic-key")
REJECTED_DIGEST = "a" * 64


def stored_model(model_id="alpha", **fields):
    """A previously flushed catalog row with a production-shaped deployment name."""
    values = dict(
        endpoint_id=ENDPOINT_ID,
        model_id=model_id,
        display_name=model_id.title(),
        gateway_alias=gateway_alias(ENDPOINT_ID, model_id, fields.get("quantization")),
        seen_at=BEFORE,
        quantization_unrecognized=False,
        copied_over_budget=False,
    )
    return EndpointModel(**(values | fields))


def catalog(*models, kind=ServerKind.UNSLOTH_STUDIO, dialect=False):
    """A synthetic successful observation from an identified model server."""
    return ProbeResult(kind, tuple(models), dialect)


class RefreshCase:
    """One endpoint, mocked I/O, and a chronological log of the actual calls."""

    def __init__(self, monkeypatch):
        """Set up fixed time and strictly in-memory gateway/session boundaries."""
        self.endpoint = ModelEndpoint(
            endpoint_id=ENDPOINT_ID,
            user_id="test-owner",
            label="Example models",
            access=EndpointAccess.PUBLIC_URL,
            public_url=URL,
            upstream_key_secret_ref="file:synthetic-ref",
            status=EndpointStatus.CONNECTED,
            server_kind=ServerKind.UNSLOTH_STUDIO,
            confirmed_server_kind=ServerKind.UNSLOTH_STUDIO,
            created_at=BEFORE - timedelta(days=1),
            last_seen_at=BEFORE,
            last_probe_at=BEFORE,
            probed_at=BEFORE,
            anthropic_dialect=False,
            studio_loaded_facts_version=3,
            models=[],
        )
        self.store = MemoryStore()
        self.settings = SimpleNamespace(
            relay=SimpleNamespace(internal_host="relay.invalid")
        )
        self.resolver, self.transport = object(), object()
        self.session = Mock(spec=AsyncSession)
        self.proxy = SimpleNamespace(delete_model=AsyncMock())
        self.calls = Mock()
        for name in ("add", "flush", "refresh"):
            self.calls.attach_mock(getattr(self.session, name), name)
        self.calls.attach_mock(self.proxy.delete_model, "delete")
        self.taken = set()
        self.held = set()
        self.refused = set()
        self.unconfirmed = set()
        self.delete_errors = {}
        self.registration_names = []
        self.result = catalog()
        self.lock = AsyncMock()
        self.probe = AsyncMock(side_effect=self.probe_at)
        self.aliases_taken = AsyncMock(side_effect=self.read_taken)
        self.aliases_held = AsyncMock(side_effect=self.read_held)
        self.register = AsyncMock(side_effect=self.register_rows)
        self.invalidate = AsyncMock()
        self.detach = AsyncMock(wraps=endpoints._detach)
        self.track = AsyncMock(wraps=endpoints._track_kept)
        self.notify = AsyncMock()
        for name, seam in (
            ("_lock", self.lock),
            ("_probe_at", self.probe),
            ("_aliases_taken", self.aliases_taken),
            ("_aliases_held", self.aliases_held),
            ("_register_models", self.register),
            ("_invalidate_studio_lane_facts", self.invalidate),
            ("_detach", self.detach),
            ("_track_kept", self.track),
            ("notify_relay_lapses", self.notify),
        ):
            monkeypatch.setattr(endpoints, name, seam)
            self.calls.attach_mock(seam, name)
        self.proxy.delete_model.side_effect = self.delete
        clock = Mock(wraps=datetime)
        clock.now.return_value = NOW
        monkeypatch.setattr(endpoints, "datetime", clock)

    async def probe_at(self, url, access, ref, store, resolver, transport):
        """Return the observation only for the configured endpoint's probe inputs."""
        assert (url, access, ref) == (
            URL,
            EndpointAccess.PUBLIC_URL,
            "file:synthetic-ref",
        )
        assert (store, resolver, transport) == (
            self.store,
            self.resolver,
            self.transport,
        )
        return TARGET, self.result

    async def read_taken(self, session, endpoint_id):
        """Return names under the requested endpoint prefix."""
        assert session is self.session
        assert endpoint_id == ENDPOINT_ID
        return set(self.taken)

    async def read_held(self, session, names):
        """Return only the registered names the supplied set actually requests."""
        assert session is self.session
        return names & self.held

    async def register_rows(self, proxy, endpoint, target, upstream_key, rows):
        """Report outcomes by model id, only for rows actually sent for registration."""
        assert (proxy, endpoint, target, upstream_key) == (
            self.proxy,
            self.endpoint,
            TARGET,
            TARGET.api_key,
        )
        assert all(row.endpoint_id == ENDPOINT_ID for row in rows)
        self.registration_names = [
            (row.model_id, row.gateway_alias, row.legacy_gateway_alias) for row in rows
        ]
        return (
            [row for row in rows if row.model_id in self.refused],
            [row for row in rows if row.model_id in self.unconfirmed],
        )

    async def delete(self, alias):
        """A gateway deletion fails only for the specified names."""
        if alias in self.delete_errors:
            raise self.delete_errors[alias]

    def keep(self, *rows):
        """Load an existing catalog, including both held deployment names."""
        self.endpoint.models = list(rows)
        self.taken = {
            name
            for row in rows
            for name in (row.gateway_alias, row.legacy_gateway_alias)
            if name is not None
        }

    async def refresh(self, result, *, prior=True, proxy=True, **options):
        """Refresh from a typed observation or ask the fake probe for that result."""
        self.result = result
        return await endpoints.refresh_endpoint(
            self.session,
            self.store,
            self.settings,
            self.proxy if proxy else None,
            self.endpoint,
            transport=self.transport,
            resolver=self.resolver,
            prior_probe=(NOW, TARGET, result) if prior else None,
            **options,
        )

    def registered(self):
        """The actual models sent to the gateway registration seam."""
        self.register.assert_awaited_once()
        return self.register.await_args.args[-1]

    def names(self):
        """The order of calls sent to the session and other I/O seams."""
        return [item[0] for item in self.calls.mock_calls]


@pytest.fixture
def case(monkeypatch):
    """A refresh with only synthetic observations and mocked remote operations."""
    return RefreshCase(monkeypatch)


def rich_probe(model_id="alpha", **fields):
    """A fully stated observation with ordinary model metadata and settings."""
    return ProbedModel(
        **(
            dict(
                model_id=model_id,
                display_name=model_id.title(),
                supports_tools=True,
                supports_vision=True,
                supports_reasoning=True,
                reasoning_style="qwen",
                reasoning_always_on=True,
                efforts=("low", "high"),
                default_effort="high",
                context_length=8192,
                loaded=True,
                model_format="GGUF",
                quantization="Q4_K_M",
                training_context_length=32768,
                parameter_count=7_000_000_000,
                size_bytes=4_000_000_000,
                parallel_slots=2,
                speculative_decoding=True,
                server_build="b1234",
                load_settings={"cache_type_kv": "q8_0"},
            )
            | fields
        )
    )


async def test_new_catalog_probes_under_lock_and_registers_after_flush(case):
    """New model facts and endpoint status are written before gateway registration."""
    case.endpoint.confirmed_server_kind = None
    case.endpoint.status = EndpointStatus.DISCONNECTED
    case.endpoint.relay_lapsed_at = BEFORE
    observed = catalog(rich_probe(), dialect=True)
    endpoint, result = await case.refresh(observed, prior=False, wait_for_lock=False)
    assert (endpoint, result) == (case.endpoint, observed)
    case.lock.assert_awaited_once_with(case.session, endpoint, wait=False)
    case.probe.assert_awaited_once_with(
        URL,
        EndpointAccess.PUBLIC_URL,
        "file:synthetic-ref",
        case.store,
        case.resolver,
        case.transport,
    )
    assert (endpoint.status, endpoint.server_kind, endpoint.confirmed_server_kind) == (
        EndpointStatus.CONNECTED,
        ServerKind.UNSLOTH_STUDIO,
        ServerKind.UNSLOTH_STUDIO,
    )
    assert endpoint.anthropic_dialect is True
    assert (endpoint.last_probe_at, endpoint.probed_at, endpoint.last_seen_at) == (
        NOW,
        NOW,
        NOW,
    )
    assert (endpoint.probe_reason, endpoint.relay_lapsed_at) == (None, None)
    (row,) = endpoint.models
    assert row.gateway_alias == "sh-12345678-alpha-q4-k-m"
    assert (row.endpoint_id, row.model_id, row.display_name) == (
        ENDPOINT_ID,
        "alpha",
        "Alpha",
    )
    assert (row.supports_tools, row.supports_vision, row.supports_reasoning) == (
        True,
        True,
        True,
    )
    assert (row.reasoning_style, row.reasoning_always_on) == ("qwen", True)
    assert (row.reasoning_efforts, row.default_reasoning_effort) == (
        ["low", "high"],
        "high",
    )
    assert (row.context_length, row.loaded, row.model_format, row.quantization) == (
        8192,
        True,
        "GGUF",
        "Q4_K_M",
    )
    assert (row.training_context_length, row.parameter_count, row.size_bytes) == (
        32768,
        7_000_000_000,
        4_000_000_000,
    )
    assert (row.parallel_slots, row.speculative_decoding, row.server_build) == (
        2,
        True,
        "b1234",
    )
    assert row.load_settings == {"cache_type_kv": "q8_0"}
    assert (
        row.copied_over_budget,
        row.quantization_unrecognized,
        row.rejected_quantization_digest,
    ) == (False, False, None)
    assert (row.seen_at, row.disappeared_at, row.gateway_detached_at) == (
        NOW,
        None,
        None,
    )
    case.session.add.assert_called_once_with(row)
    case.aliases_taken.assert_awaited_once_with(case.session, ENDPOINT_ID)
    case.aliases_held.assert_awaited_once_with(case.session, set())
    assert case.registered() == [row]
    case.invalidate.assert_awaited_once_with(case.session, ENDPOINT_ID)
    case.notify.assert_not_awaited()
    assert case.names() == [
        "_lock",
        "_probe_at",
        "_aliases_taken",
        "_aliases_held",
        "add",
        "flush",
        "_register_models",
        "_invalidate_studio_lane_facts",
        "flush",
    ]


def rich_row(**fields):
    """The persisted facts from an earlier full probe, with a standing certificate."""
    row = stored_model(
        **(
            dict(
                supports_tools=True,
                supports_vision=True,
                supports_reasoning=True,
                reasoning_style="qwen",
                reasoning_always_on=True,
                reasoning_efforts=["low", "high"],
                default_reasoning_effort="high",
                context_length=8192,
                loaded=True,
                model_format="GGUF",
                quantization="Q4_K_M",
                training_context_length=32768,
                parameter_count=7_000_000_000,
                size_bytes=4_000_000_000,
                parallel_slots=2,
                speculative_decoding=True,
                server_build="b1234",
                judge_certified_at=BEFORE,
            )
            | fields
        )
    )
    row.load_settings = {"cache_type_kv": "q8_0"}
    return row


@pytest.mark.parametrize("full_registration", ["on-read", "explicit", "unfinished"])
async def test_sparse_probe_keeps_known_facts_and_certificate(case, full_registration):
    """Silence is not a changed fact; manual or unfinished refresh still registers."""
    row = rich_row()
    case.keep(row)
    if full_registration == "unfinished":
        case.endpoint.last_probe_at = None
    observed = catalog(ProbedModel("alpha", "Alpha"), kind=ServerKind.OPENAI_COMPATIBLE)
    await case.refresh(observed, reregister_unchanged=full_registration == "explicit")
    assert case.endpoint.confirmed_server_kind is ServerKind.UNSLOTH_STUDIO
    assert case.endpoint.server_kind is ServerKind.OPENAI_COMPATIBLE
    assert (row.supports_tools, row.supports_vision, row.supports_reasoning) == (
        True,
        True,
        True,
    )
    assert (
        row.reasoning_style,
        row.reasoning_always_on,
        row.reasoning_efforts,
        row.default_reasoning_effort,
    ) == ("qwen", True, ["low", "high"], "high")
    assert (row.loaded, row.context_length, row.model_format, row.quantization) == (
        True,
        8192,
        "GGUF",
        "Q4_K_M",
    )
    assert (row.training_context_length, row.parameter_count, row.size_bytes) == (
        32768,
        7_000_000_000,
        4_000_000_000,
    )
    assert (row.parallel_slots, row.speculative_decoding, row.server_build) == (
        2,
        True,
        "b1234",
    )
    assert row.judge_certified_at == BEFORE
    assert row.judge_certification_reason is None
    assert row.load_settings == {}
    assert row.copied_over_budget is False
    assert row.seen_at == NOW
    assert case.registered() == ([] if full_registration == "on-read" else [row])
    case.probe.assert_not_awaited()
    case.session.add.assert_not_called()
    case.aliases_held.assert_awaited_once_with(
        case.session, {"sh-12345678-alpha-q4-k-m"}
    )


async def test_explicit_false_and_changed_facts_replace_stored_values(case):
    """False flags and empty effort tiers replace facts and void certification."""
    row = rich_row()
    case.keep(row)
    updated = rich_probe(
        display_name="New Alpha",
        supports_tools=False,
        supports_vision=False,
        supports_reasoning=False,
        reasoning_always_on=False,
        reasoning_style="other",
        efforts=(),
        default_effort=None,
        context_length=4096,
        loaded=False,
        training_context_length=16384,
        parameter_count=8_000_000_000,
        size_bytes=5_000_000_000,
        parallel_slots=1,
        speculative_decoding=False,
        server_build="b2345",
        load_settings={"cache_type_kv": "f16"},
    )
    await case.refresh(catalog(updated), reregister_unchanged=False)
    assert (
        row.display_name,
        row.supports_tools,
        row.supports_vision,
        row.supports_reasoning,
    ) == ("New Alpha", False, False, False)
    assert (
        row.reasoning_style,
        row.reasoning_always_on,
        row.reasoning_efforts,
        row.default_reasoning_effort,
    ) == ("other", False, [], None)
    assert (row.context_length, row.loaded, row.training_context_length) == (
        4096,
        False,
        16384,
    )
    assert (
        row.parameter_count,
        row.size_bytes,
        row.parallel_slots,
        row.speculative_decoding,
        row.server_build,
    ) == (8_000_000_000, 5_000_000_000, 1, False, "b2345")
    assert row.load_settings == {"cache_type_kv": "f16"}
    assert row.judge_certified_at is None
    assert row.judge_certification_reason == "the served model changed; certify again"
    assert case.registered() == [row]


@pytest.mark.parametrize(
    ("field", "value"),
    [("reasoning_always_on", False), ("reasoning_style", "other")],
)
async def test_reasoning_switch_reregisters_without_voiding_certificate(
    case, field, value
):
    """A changed switch is registration state, not a changed served-model fact."""
    row = rich_row()
    case.keep(row)
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha", **{field: value})),
        reregister_unchanged=False,
    )
    assert getattr(row, field) == value
    assert row.judge_certified_at == BEFORE
    assert case.registered() == [row]


@pytest.mark.parametrize(
    "state",
    [
        "unknown",
        "unknown-marked",
        "copied",
        "over-budget",
        "non-studio",
        "non-studio-marked",
    ],
)
async def test_active_load_settings_are_preserved_replaced_or_cleared(case, state):
    """Keep silent Studio settings; copy stated ones or clear when required."""
    row = rich_row()
    if state in {"unknown-marked", "copied", "non-studio-marked"}:
        row.copied_over_budget = True
        row.load_settings = {}
    case.keep(row)
    updates = (
        {"load_settings": {"cache_type_kv": "f16"}}
        if state == "copied"
        else {"copied_over_budget": True}
        if state == "over-budget"
        else {}
    )
    kind = (
        ServerKind.OPENAI_COMPATIBLE
        if state in {"non-studio", "non-studio-marked"}
        else ServerKind.UNSLOTH_STUDIO
    )
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha", **updates), kind=kind),
        reregister_unchanged=False,
    )
    expected = (
        {"cache_type_kv": "q8_0"}
        if state == "unknown"
        else {"cache_type_kv": "f16"}
        if state == "copied"
        else {}
    )
    assert row.load_settings == expected
    assert row.copied_over_budget is (state in {"unknown-marked", "over-budget"})
    assert row.judge_certified_at == BEFORE
    assert case.registered() == []


@pytest.mark.parametrize("enriched", [False, True])
async def test_partial_family_report_preserves_exact_build_until_enriched(
    case, enriched
):
    """A partial family report must not erase a previously stated exact variant."""
    row = rich_row(quantization="UD-IQ1_M")
    case.keep(row)
    observed = ProbedModel(
        "alpha", "Alpha", quantization="IQ1_M", llama_cpp_enriched=enriched
    )
    await case.refresh(catalog(observed), reregister_unchanged=False)
    if enriched:
        assert (row.quantization, row.gateway_alias, row.judge_certified_at) == (
            "IQ1_M",
            "sh-12345678-alpha-iq1-m",
            None,
        )
        assert case.registered() == [row]
        case.proxy.delete_model.assert_awaited_once_with("sh-12345678-alpha-ud-iq1-m")
    else:
        assert (row.quantization, row.gateway_alias, row.judge_certified_at) == (
            "UD-IQ1_M",
            "sh-12345678-alpha-ud-iq1-m",
            BEFORE,
        )
        assert case.registered() == []
        case.proxy.delete_model.assert_not_awaited()


async def test_folder_only_build_does_not_clear_prior_refusal(case):
    """A folder-derived family is not a fresh report of the rejected build."""
    row = rich_row(
        quantization=None,
        quantization_unrecognized=True,
        rejected_quantization_digest=REJECTED_DIGEST,
        judge_certified_at=None,
    )
    case.keep(row)
    await case.refresh(
        catalog(
            ProbedModel(
                "alpha", "Alpha", quantization="Q4_K_M", quantization_from_folder=True
            )
        ),
        reregister_unchanged=False,
    )
    assert (
        row.quantization,
        row.quantization_unrecognized,
        row.rejected_quantization_digest,
    ) == (None, True, REJECTED_DIGEST)
    assert row.build_refused
    assert row.effective_quantization is None
    assert case.registered() == []


async def test_rejected_report_removes_observed_build_and_certificate(case):
    """A rejected typed report stores its digest and clears the earlier known build."""
    row = rich_row()
    case.keep(row)
    await case.refresh(
        catalog(
            ProbedModel("alpha", "Alpha", rejected_quantization_digest=REJECTED_DIGEST)
        ),
        reregister_unchanged=False,
    )
    assert (
        row.quantization,
        row.quantization_unrecognized,
        row.rejected_quantization_digest,
    ) == (None, True, REJECTED_DIGEST)
    assert row.build_refused
    assert row.judge_certified_at is None
    assert row.judge_certification_reason == "the served model changed; certify again"
    assert case.registered() == [row]


async def test_stated_build_replaces_old_refusal_and_reregisters(case):
    """A newly stated recognized build clears a previous refusal and renames the row."""
    row = rich_row(
        quantization=None,
        quantization_unrecognized=True,
        rejected_quantization_digest=REJECTED_DIGEST,
        judge_certified_at=None,
    )
    case.keep(row)
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha", quantization="Q4_K_M")),
        reregister_unchanged=False,
    )
    assert (
        row.quantization,
        row.quantization_unrecognized,
        row.rejected_quantization_digest,
    ) == ("Q4_K_M", False, None)
    assert row.gateway_alias == "sh-12345678-alpha-q4-k-m"
    assert case.registered() == [row]
    case.proxy.delete_model.assert_awaited_once_with("sh-12345678-alpha")


async def test_new_identified_kind_clears_old_catalog_facts_and_certificates(case):
    """A different identified server does not inherit the old observed build or mark."""
    current = rich_row(
        quantization=None,
        quantization_unrecognized=True,
        rejected_quantization_digest=REJECTED_DIGEST,
        judge_certified_at=None,
    )
    missing = stored_model(
        "missing",
        model_format="GGUF",
        quantization="Q4_K_M",
        quantization_unrecognized=False,
        judge_certified_at=BEFORE,
    )
    marked_missing = stored_model(
        "marked",
        model_format="GGUF",
        quantization_unrecognized=True,
        rejected_quantization_digest=REJECTED_DIGEST,
    )
    case.keep(current, missing, marked_missing)
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha"), kind=ServerKind.VLLM),
        reregister_unchanged=False,
    )
    assert case.endpoint.confirmed_server_kind is ServerKind.VLLM
    for row in (current, missing, marked_missing):
        assert (
            row.model_format,
            row.quantization,
            row.quantization_unrecognized,
            row.rejected_quantization_digest,
        ) == (None, None, False, None)
        assert row.judge_certified_at is None
    assert (
        missing.judge_certification_reason == "the served model changed; certify again"
    )
    assert (missing.disappeared_at, missing.gateway_detached_at) == (NOW, NOW)
    assert (marked_missing.disappeared_at, marked_missing.gateway_detached_at) == (
        NOW,
        NOW,
    )
    assert current.disappeared_at is None
    assert case.registered() == [current]
    assert case.detach.await_args_list == [
        call(case.proxy, missing, NOW),
        call(case.proxy, marked_missing, NOW),
    ]


@pytest.mark.parametrize("proxy", [True, False])
async def test_readvertised_model_is_visible_and_registered_again(case, proxy):
    """A reappearing model loses its disappearance mark and old certification."""
    row = rich_row(disappeared_at=BEFORE, gateway_detached_at=BEFORE)
    case.keep(row)
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha")), proxy=proxy, reregister_unchanged=False
    )
    assert row.disappeared_at is None
    assert row.gateway_detached_at == (None if proxy else NOW)
    assert row.judge_certified_at is None
    assert row.judge_certification_reason == "the served model changed; certify again"
    if proxy:
        assert case.registered() == [row]
    else:
        case.register.assert_not_awaited()


async def test_gateway_results_hide_uncertain_and_existing_refused_rows(case):
    """A refused new row is dropped, uncertain rows kept hidden, old names restored."""
    retry = rich_row(legacy_gateway_alias="sh-12345678-alpha")
    case.keep(retry)
    old, legacy = retry.gateway_alias, retry.legacy_gateway_alias
    case.refused = {"alpha", "beta"}
    case.unconfirmed = {"gamma"}
    observed = catalog(
        ProbedModel("alpha", "Zulu", quantization="Q8_0"),
        ProbedModel("beta", "Beta"),
        ProbedModel("gamma", "Gamma"),
    )
    with pytest.raises(endpoints.GatewayUnconfirmed) as exc:
        await case.refresh(observed, reregister_unchanged=False)
    assert (
        str(exc.value) == "the gateway did not confirm Beta, Gamma, Zulu; refresh again"
    )
    assert [row.model_id for row in case.endpoint.models] == ["alpha", "gamma"]
    assert (retry.gateway_alias, retry.legacy_gateway_alias) == (old, legacy)
    assert retry.disappeared_at == NOW
    gamma = case.endpoint.models[1]
    assert (gamma.disappeared_at, gamma.gateway_detached_at) == (NOW, None)
    assert [row.model_id for row in case.registered()] == ["alpha", "beta", "gamma"]
    assert case.registration_names == [
        ("alpha", "sh-12345678-alpha-q8-0", None),
        ("beta", "sh-12345678-beta", None),
        ("gamma", "sh-12345678-gamma", None),
    ]
    case.proxy.delete_model.assert_not_awaited()
    case.track.assert_not_awaited()
    case.invalidate.assert_awaited_once_with(case.session, ENDPOINT_ID)
    assert case.names()[-2:] == ["_invalidate_studio_lane_facts", "flush"]


@pytest.mark.parametrize("delete_fails", [False, True])
async def test_rename_registers_new_name_before_retiring_old_name(case, delete_fails):
    """Retire old names after registration, retaining a failed deletion."""
    row = rich_row()
    case.keep(row)
    old = row.gateway_alias
    if delete_fails:
        case.delete_errors[old] = TimeoutError("mock deletion timed out")
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha", quantization="Q8_0")),
        reregister_unchanged=False,
    )
    assert row.gateway_alias == "sh-12345678-alpha-q8-0"
    assert row.legacy_gateway_alias == (old if delete_fails else None)
    assert case.registered() == [row]
    case.proxy.delete_model.assert_awaited_once_with(old)
    case.track.assert_awaited_once()
    rename, kept = case.track.await_args.args[1:]
    assert (rename.row, rename.alias, rename.legacy, rename.retire) == (
        row,
        old,
        None,
        [old],
    )
    assert kept == ([old] if delete_fails else [])
    assert case.names() == [
        "_lock",
        "_aliases_taken",
        "_aliases_held",
        "flush",
        "_register_models",
        "delete",
        "_track_kept",
        "_invalidate_studio_lane_facts",
        "flush",
    ]


async def test_retiring_legacy_name_alone_still_registers_row(case):
    """A build change can retire a legacy name while the primary already fits."""
    row = rich_row(
        gateway_alias="sh-12345678-alpha-q8-0",
        legacy_gateway_alias="sh-12345678-alpha",
        quantization="Q4_K_M",
    )
    case.keep(row)
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha", quantization="Q8_0")),
        reregister_unchanged=False,
    )
    assert row.gateway_alias == "sh-12345678-alpha-q8-0"
    assert row.legacy_gateway_alias is None
    assert case.registered() == [row]
    case.proxy.delete_model.assert_awaited_once_with("sh-12345678-alpha")


@pytest.mark.parametrize("held", [True, False])
async def test_old_deployment_name_moves_only_after_its_job_releases_it(case, held):
    """An unchanged model can move to a fitting alias after its held job releases."""
    row = rich_row(gateway_alias="sh-12345678-alpha")
    unchanged = stored_model("unchanged")
    case.keep(row, unchanged)
    if held:
        case.held.add(row.gateway_alias)
    await case.refresh(
        catalog(ProbedModel("alpha", "Alpha"), ProbedModel("unchanged", "Unchanged")),
        reregister_unchanged=False,
    )
    assert row.judge_certified_at == BEFORE
    assert case.aliases_held.await_args == call(
        case.session,
        {
            "sh-12345678-alpha",
            "sh-12345678-unchanged",
        },
    )
    if held:
        assert (row.gateway_alias, row.legacy_gateway_alias) == (
            "sh-12345678-alpha",
            None,
        )
        assert case.registered() == []
    else:
        assert (row.gateway_alias, row.legacy_gateway_alias) == (
            "sh-12345678-alpha-q4-k-m",
            "sh-12345678-alpha",
        )
        assert case.registered() == [row]
        assert case.registration_names == [
            ("alpha", "sh-12345678-alpha-q4-k-m", "sh-12345678-alpha")
        ]
    case.proxy.delete_model.assert_not_awaited()


async def test_different_kind_voids_certificate_even_with_same_served_facts(case):
    """A certificate belongs to its identified server even if its reports agree."""
    row = rich_row()
    case.keep(row)
    await case.refresh(
        catalog(
            ProbedModel("alpha", "Alpha", model_format="GGUF", quantization="Q4_K_M"),
            kind=ServerKind.LLAMACPP,
        ),
        reregister_unchanged=False,
    )
    assert case.endpoint.confirmed_server_kind is ServerKind.LLAMACPP
    assert row.quantization == "Q4_K_M"
    assert row.judge_certified_at is None
    assert row.judge_certification_reason == "the served model changed; certify again"
    assert case.registered() == []


async def test_disappeared_models_detach_only_when_not_already_detached(case):
    """Keep a failed delete for retry; detached rows are untouched."""
    present = stored_model("present")
    gone = stored_model("gone")
    already = stored_model("already", disappeared_at=BEFORE, gateway_detached_at=BEFORE)
    failed = stored_model("failed", disappeared_at=BEFORE)
    case.keep(present, gone, already, failed)
    case.delete_errors[failed.gateway_alias] = LiteLlmProxyError("mock delete failed")
    await case.refresh(
        catalog(ProbedModel("present", "Present")), reregister_unchanged=False
    )
    assert (present.disappeared_at, present.gateway_detached_at) == (None, None)
    assert (gone.disappeared_at, gone.gateway_detached_at) == (NOW, NOW)
    assert (already.disappeared_at, already.gateway_detached_at) == (BEFORE, BEFORE)
    assert (failed.disappeared_at, failed.gateway_detached_at) == (BEFORE, None)
    assert case.detach.await_args_list == [
        call(case.proxy, gone, NOW),
        call(case.proxy, failed, NOW),
    ]
    assert case.proxy.delete_model.await_args_list == [
        call(gone.gateway_alias),
        call(failed.gateway_alias),
    ]
    assert case.registered() == []
    assert case.names()[-2:] == ["_invalidate_studio_lane_facts", "flush"]
