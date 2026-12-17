"""The gateway callback that keeps each person's call as a record in GCS."""

from __future__ import annotations

import asyncio
import copy
import gzip
import importlib.util
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, VirtualKeyRequest
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.models.credential import CredentialProvider
from ge_core.models.saved_key_routes import (
    RECORD_SWITCH_FIELD,
    RECORD_SWITCH_OFF,
    SAVED_KEY_ENTRY_PREFIX,
    record_switch_credential_name,
    saved_key_route,
)

# Pre-load Harbor's LiteLLM module at collection so the one-time import, which
# `ge_callbacks` also needs, is not charged to the first record test's phase.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
CALLBACKS = ROOT / "infra" / "litellm" / "callbacks"
#: Real calls through front door and LiteLLM 1.100.4, keys redacted (logbook Step 20).
EVENTS = Path(__file__).parent / "fixtures" / "gateway-call-events-2026-11-10.jsonl"
PROVIDER_KEY = "sk-ant-api03-not-a-real-key-but-shaped-like-one"


def _module():
    """Load the callback by path beside ge_callbacks, which it imports."""
    sys.path.insert(0, str(CALLBACKS))
    try:
        spec = importlib.util.spec_from_file_location(
            "ge_call_records", CALLBACKS / "ge_call_records.py"
        )
        if spec is None or spec.loader is None:
            raise AssertionError("cannot load ge_call_records.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(CALLBACKS))
    return module


def _events() -> dict[str, dict]:
    """Each probe's event by label: its outcome and the kwargs LiteLLM passed."""
    return {
        row["probe"]: row
        for row in (json.loads(line) for line in EVENTS.read_text().splitlines())
    }


def _kwargs(
    probe: str, *, headers: dict | None = None, auth: dict | None = None
) -> dict:
    """A copy of one probe's kwargs, with added headers or other key metadata."""
    kwargs = copy.deepcopy(_events()[probe]["kwargs"])
    request = kwargs["litellm_params"]["proxy_server_request"]
    request["headers"].update(headers or {})
    if auth is not None:
        kwargs["standard_logging_object"]["metadata"]["user_api_key_auth_metadata"] = (
            auth
        )
    return kwargs


class _Bucket:
    """Stands in for the GCS upload: keeps each object it is handed."""

    def __init__(self) -> None:
        """Start with no objects."""
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}

    def upload(
        self, bucket: str, name: str, data: bytes, metadata: dict[str, str]
    ) -> None:
        """Keep one object's bytes and metadata under its name."""
        assert bucket == "ge-test-gateway-calls"
        self.objects[name] = (data, metadata)

    def record(self) -> dict:
        """The one record written, decoded."""
        assert len(self.objects) == 1, self.objects.keys()
        data, _ = next(iter(self.objects.values()))
        return json.loads(gzip.decompress(data))


async def _switch_on(name: str) -> tuple[dict, dict]:
    """Each owner's switch as the gateway holds it once asked: recording on."""
    return {RECORD_SWITCH_FIELD: "on"}, {}


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch):
    """A loaded module whose uploads land in a _Bucket, with recording on."""
    module = _module()
    store = _Bucket()
    monkeypatch.setenv(module.BUCKET_ENV, "ge-test-gateway-calls")
    monkeypatch.setattr(module, "_upload", store.upload)
    monkeypatch.setattr(module, "read_saved_key", _switch_on)
    return module, store


@pytest.mark.parametrize(
    ("probe", "route", "model", "provider", "stream", "status"),
    [
        (
            "anthropic-messages",
            "/v1/messages",
            "claude-haiku-5-5",
            "anthropic",
            False,
            "success",
        ),
        (
            "anthropic-messages-stream",
            "/v1/messages",
            "claude-haiku-5-5",
            "anthropic",
            True,
            "success",
        ),
        (
            "openai-chat",
            "/v1/chat/completions",
            "gpt-6-luna",
            "openai",
            False,
            "success",
        ),
        (
            "openai-chat-stream",
            "/v1/chat/completions",
            "gpt-6-luna",
            "openai",
            True,
            "success",
        ),
        ("openai-responses", "/v1/responses", "gpt-6-luna", "openai", False, "success"),
        (
            "openai-responses-stream",
            "/v1/responses",
            "gpt-6-luna",
            "openai",
            True,
            "success",
        ),
        (
            "anthropic-stream-client-disconnected",
            "/v1/messages",
            "claude-haiku-5-5",
            "anthropic",
            True,
            "client_disconnected",
        ),
        (
            "anthropic-bad-model",
            "/v1/messages",
            "claude-no-such-model",
            "anthropic",
            False,
            "failure",
        ),
    ],
)
def test_every_route_builds_a_record_from_what_litellm_passes(
    probe: str, route: str, model: str, provider: str, stream: bool, status: str
) -> None:
    """Each real event gives its owner, route, model as the client named it, status."""
    record = _module().build_record(_kwargs(probe))

    assert record is not None
    assert record["owner"] == {
        "user_id": "live-check",
        "key_kind": "se",
        "se_key": "fdf8c44318fa",
        "saved_key": record["request"]["headers"]["x-ge-saved-key"],
    }
    assert (record["route"], record["model"], record["provider"]) == (
        route,
        model,
        provider,
    )
    assert (record["stream"], record["status"]) == (stream, status)
    assert record["request"]["body"]["model"] == model


def test_a_dropped_stream_is_not_recorded_as_a_finished_reply() -> None:
    """LiteLLM logs it as success with finish_reason stop; the 499 it also sets makes
    it client_disconnected."""
    record = _module().build_record(_kwargs("anthropic-stream-client-disconnected"))

    assert record["status"] == "client_disconnected"
    assert record["error"]["code"] == "499"
    assert record["error"]["class"] == "ClientDisconnected"


def test_a_failure_keeps_its_error_without_a_traceback() -> None:
    """The made-up model is recorded with the provider's 404 and message."""
    record = _module().build_record(_kwargs("anthropic-bad-model"))

    assert record["error"]["code"] == "404"
    assert "claude-no-such-model" in record["error"]["message"]
    assert "traceback" not in json.dumps(record)


def test_a_stream_is_timed_from_its_arrival_not_litellms_first_byte() -> None:
    """LiteLLM's clock reads ~3 ms on an Anthropic stream; arrival gives real time."""
    kwargs = _kwargs("anthropic-messages-stream")
    slo = kwargs["standard_logging_object"]
    arrival = kwargs["litellm_params"]["proxy_server_request"]["arrival_time"]

    record = _module().build_record(kwargs)

    assert slo["endTime"] - slo["startTime"] < 0.05
    assert record["duration_ms"] == round((slo["endTime"] - arrival) * 1000)
    assert record["duration_ms"] > 100
    assert record["first_token_at"] is not None


def test_usage_carries_cache_and_token_counts() -> None:
    """Token counts come from the payload, cache tokens from LiteLLM's usage object."""
    record = _module().build_record(_kwargs("anthropic-messages"))

    assert record["usage"]["prompt_tokens"] == 367
    assert record["usage"]["completion_tokens"] == 4
    assert record["usage"]["cache_read_input_tokens"] == 0
    assert record["cost_usd"] > 0


def test_the_body_drops_what_litellm_added_on_the_chat_route() -> None:
    """LiteLLM's metadata on that route holds request headers, the hop token too."""
    kwargs = _kwargs("openai-chat-stream")
    body = kwargs["litellm_params"]["proxy_server_request"]["body"]
    body["metadata"]["headers"] = {"x-serverless-authorization": "Bearer hop-token"}

    record = _module().build_record(kwargs)

    assert set(record["request"]["body"]) == {"messages", "model", "stream"}
    assert "hop-token" not in json.dumps(record)


def test_the_body_keeps_a_clients_own_metadata_on_the_messages_route() -> None:
    """There LiteLLM writes litellm_metadata, so metadata is what Claude Code sent."""
    kwargs = _kwargs("anthropic-messages")
    body = kwargs["litellm_params"]["proxy_server_request"]["body"]
    body["metadata"] = {"user_id": "user_abc_account_def_session_ghi"}

    record = _module().build_record(kwargs)

    assert record["request"]["body"]["metadata"] == {
        "user_id": "user_abc_account_def_session_ghi"
    }
    assert {"system", "tools", "messages"} <= set(record["request"]["body"])
    assert not {"api_base", "litellm_call_id", "litellm_metadata"} & set(
        record["request"]["body"]
    )


async def test_a_url_model_and_level_leave_the_clients_request_in_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiteLLM logs the body as the saved-key hook left it; the record puts back the
    client's own model and thinking and keeps the address's choices as headers."""
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.litellm_pre_call_utils import (
        refresh_proxy_server_request_body_snapshot,
    )

    module = _module()
    hook = sys.modules["ge_callbacks"]
    route = saved_key_route(uuid4(), CredentialProvider.ANTHROPIC)
    assert route is not None

    async def held(name: str) -> tuple[dict, dict]:
        """The owner's saved key as LiteLLM's credentials table holds it."""
        values = {"api_key": PROVIDER_KEY, "api_base": "https://api.anthropic.com"}
        return values, {"ge_entry": route.entry}

    monkeypatch.setattr(hook, "read_saved_key", held)
    kwargs = _kwargs(
        "anthropic-messages",
        headers={"x-ge-model": "claude-sonnet-5-5", "x-ge-reasoning": "xhigh"},
    )
    request = kwargs["litellm_params"]["proxy_server_request"]
    thinking = {"type": "enabled", "budget_tokens": 1024}
    data = {**request["body"], "model": "claude-opus-5-5", "thinking": thinking}
    data.pop("api_base")
    data["proxy_server_request"] = request
    auth_metadata = kwargs["standard_logging_object"]["metadata"]
    auth = UserAPIKeyAuth(metadata=auth_metadata["user_api_key_auth_metadata"])

    await hook.proxy_handler_instance.async_pre_call_hook(
        auth, None, data, "anthropic_messages"
    )
    refresh_proxy_server_request_body_snapshot(data)
    record = module.build_record(kwargs)

    body = record["request"]["body"]
    assert data["reasoning_effort"] == "xhigh"
    assert data["cache_control_injection_points"]
    assert "cache_control_injection_points" not in body
    assert body["model"] == "claude-opus-5-5"
    assert body["thinking"] == thinking
    assert "reasoning_effort" not in body
    assert record["request"]["headers"]["x-ge-model"] == "claude-sonnet-5-5"
    assert record["request"]["headers"]["x-ge-reasoning"] == "xhigh"


def test_the_body_drops_the_session_fields_litellm_adds() -> None:
    """With the session header through, LiteLLM writes these into the body (live record,
    2026-11-10); the client never sent them, and the record keeps the id in `ids`."""
    session = "5880b85e-a657-4e0e-ac0c-946e2ed785d8"
    kwargs = _kwargs(
        "anthropic-messages", headers={"x-claude-code-session-id": session}
    )
    body = kwargs["litellm_params"]["proxy_server_request"]["body"]
    body.update(litellm_session_id=session, litellm_trace_id=session)

    record = _module().build_record(kwargs)

    assert "litellm_session_id" not in record["request"]["body"]
    assert "litellm_trace_id" not in record["request"]["body"]
    assert record["ids"]["session"] == session


def test_no_key_reaches_a_written_record(bucket) -> None:
    """Body credentials are dropped and the provider key's value is cut everywhere."""
    module, store = bucket
    kwargs = _kwargs("anthropic-bad-model")
    kwargs["api_key"] = PROVIDER_KEY
    kwargs["litellm_params"]["proxy_server_request"]["body"]["api_key"] = PROVIDER_KEY
    kwargs["standard_logging_object"]["error_information"]["error_message"] = (
        f"invalid x-api-key {PROVIDER_KEY}"
    )

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(kwargs, None, None, None)
    )

    data, metadata = next(iter(store.objects.values()))
    text = gzip.decompress(data).decode()
    assert PROVIDER_KEY not in text and PROVIDER_KEY not in json.dumps(metadata)
    assert "authorization" not in json.loads(text)["request"]["headers"]


@pytest.mark.parametrize(
    ("headers", "session", "group"),
    [
        (
            {"x-claude-code-session-id": "cc-1", "x-claude-code-agent-id": "a-2"},
            "cc-1",
            "cc-1",
        ),
        ({"session-id": "codex-9"}, "codex-9", "codex-9"),
        ({"x-claude-code-session-id": "a/b c"}, "a/b c", "a_b_c"),
        ({}, None, "none/2026-11-11"),
    ],
)
def test_a_record_is_kept_under_its_owner_and_session(
    bucket, headers: dict, session: str | None, group: str
) -> None:
    """The client's session header names the folder; none falls back to the date."""
    module, store = bucket

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("anthropic-messages", headers=headers), None, None, None
        )
    )

    name, (_, metadata) = next(iter(store.objects.items()))
    assert name.startswith(f"users/live-check/sessions/{group}/2026")
    assert name.endswith(".json.gz")
    assert metadata.get("session") == session
    assert store.record()["ids"]["agent"] == headers.get("x-claude-code-agent-id")


async def test_a_job_keys_metadata_names_its_owner_job_and_trial() -> None:
    """Pinned to what mint_virtual_key sends, so a renamed field fails here."""
    sent: dict = {}

    def respond(request: httpx.Request) -> httpx.Response:
        """Keep the minted key's metadata and answer as LiteLLM does."""
        body = json.loads(request.read())
        assert request.url.path == "/key/generate"
        sent.update(body["metadata"])
        return httpx.Response(
            200,
            json={
                "key": "sk-run-secret",
                "token_id": "hashed-token-id",
                "key_alias": body["key_alias"],
                "spend": 0,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        await client.mint_virtual_key(
            VirtualKeyRequest(
                job_id=UUID(int=1),
                trial_id=UUID(int=2),
                user_id="contributor-7",
                model="openrouter/inclusionai/ling-3.0-flash-fin:free",
            )
        )

    record = _module().build_record(_kwargs("openai-chat", auth=sent))

    assert record["owner"] == {
        "user_id": "contributor-7",
        "key_kind": "job",
        "job_id": str(UUID(int=1)),
        "trial_id": str(UUID(int=2)),
        "saved_key": "oai_main_2_api",
    }
    assert (
        _module()
        .object_name(record)
        .startswith(f"users/contributor-7/sessions/trial-{UUID(int=2)}/")
    )


def test_a_call_no_person_owns_is_not_recorded(bucket) -> None:
    """A master-key or catalog call carries no owner metadata, so nothing is written."""
    module, store = bucket

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("openai-chat", auth={}), None, None, None
        )
    )

    assert store.objects == {}


@pytest.mark.parametrize(("stored", "kept"), [("off", 0), ("on", 1)])
def test_the_owners_switch_is_read_on_each_call(
    bucket, monkeypatch: pytest.MonkeyPatch, stored: str, kept: int
) -> None:
    """The switch credential is read from LiteLLM's database per call, as saved keys
    are, so turning recording off or back on counts from the next call."""
    module, store = bucket
    reads: list[str] = []

    async def switch(name: str) -> tuple[dict, dict]:
        """The owner's switch credential as PR 1's read_saved_key returns it."""
        reads.append(name)
        return {module.RECORD_SWITCH: stored}, {}

    monkeypatch.setattr(module, "read_saved_key", switch)

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("anthropic-messages"), None, None, None
        )
    )

    assert len(store.objects) == kept
    assert reads == [record_switch_credential_name("live-check")]


def _gateway_without_switch(
    module, monkeypatch: pytest.MonkeyPatch, *, api: int, writes: str | None
) -> list[str]:
    """Point the module at a gateway database holding no switch and an API that
    answers *api*, writing *writes* first when given; returns the asked owners."""
    held: dict[str, tuple[dict, dict]] = {}
    asked: list[str] = []

    async def read(name: str) -> tuple[dict, dict] | None:
        """The gateway's credential table, empty until the API writes the switch."""
        return held.get(name)

    async def ask(user_id: str) -> int:
        """The API settles the owner's switch from their row onto this gateway."""
        asked.append(user_id)
        if writes is not None:
            name = record_switch_credential_name(user_id)
            held[name] = ({RECORD_SWITCH_FIELD: writes}, {})
        return api

    monkeypatch.setattr(module, "read_saved_key", read)
    monkeypatch.setattr(module, "ask_api_for_switch", ask)
    return asked


@pytest.mark.parametrize(("stored", "kept"), [(RECORD_SWITCH_OFF, 0), ("on", 1)])
def test_a_gateway_without_the_switch_asks_the_api_before_recording(
    bucket, monkeypatch: pytest.MonkeyPatch, stored: str, kept: int
) -> None:
    """A gateway database with no switch, such as a new one after a move, gets it
    from the owner's row first, so an opt-out stored there still holds."""
    module, store = bucket
    asked = _gateway_without_switch(module, monkeypatch, api=204, writes=stored)

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("anthropic-messages"), None, None, None
        )
    )

    assert asked == ["live-check"]
    assert len(store.objects) == kept


@pytest.mark.parametrize("api", [503, 404, 204])
def test_no_record_is_kept_while_the_api_cannot_supply_the_switch(
    bucket, monkeypatch: pytest.MonkeyPatch, api: int
) -> None:
    """An unknown switch may be an opt-out, so the call goes unrecorded until the
    API writes it; a 204 that left no switch is still unknown."""
    module, store = bucket
    asked = _gateway_without_switch(module, monkeypatch, api=api, writes=None)

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("anthropic-messages"), None, None, None
        )
    )

    assert asked == ["live-check"]
    assert store.objects == {}


def test_the_switch_credential_name_matches_the_registry() -> None:
    """The callback has no ge-core; this pins its copy of the name and off value."""
    module = _module()

    assert module.record_switch_credential_name("live-check") == (
        record_switch_credential_name("live-check")
    )
    assert module.RECORD_SWITCH_OFF == RECORD_SWITCH_OFF
    assert module.RECORD_SWITCH == RECORD_SWITCH_FIELD


def test_no_bucket_configured_writes_nothing(
    bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local LiteLLM without the bucket setting keeps no records."""
    module, store = bucket
    monkeypatch.delenv(module.BUCKET_ENV)

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("anthropic-messages"), None, None, None
        )
    )

    assert store.objects == {}


async def test_the_failure_hook_returns_before_the_write(bucket, monkeypatch) -> None:
    """LiteLLM runs it before the error reaches the client; GCS must not hold it up."""
    module, store = bucket
    release = asyncio.Event()
    written = asyncio.Event()

    async def slow_keep(record, provider_key):
        """A write that waits until the test lets it finish."""
        await release.wait()
        written.set()

    monkeypatch.setattr(module, "keep", slow_keep)
    await module.proxy_handler_instance.async_log_failure_event(
        _kwargs("anthropic-bad-model"), None, None, None
    )

    assert not written.is_set()
    release.set()
    await asyncio.wait_for(written.wait(), 1)


def test_compression_runs_off_the_event_loop(bucket, monkeypatch) -> None:
    """Gzipping a large record took ~16 ms; on the loop it stalls every other call."""
    module, store = bucket
    threads: list[int] = []

    def compress(data: bytes) -> bytes:
        """The real gzip, noting which thread ran it."""
        threads.append(threading.get_ident())
        return gzip.compress(data)

    monkeypatch.setattr(module, "gzip", SimpleNamespace(compress=compress))

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("anthropic-messages"), None, None, None
        )
    )

    assert store.record()["status"] == "success"
    assert threads and threading.get_ident() not in threads


def test_a_failed_upload_is_logged_not_raised(bucket, monkeypatch, caplog) -> None:
    """A lost record must never fail or slow the call it describes."""
    module, _ = bucket

    def broken(*_args):
        """An upload that fails the way GCS can."""
        raise OSError("connection reset")

    monkeypatch.setattr(module, "_upload", broken)

    asyncio.run(
        module.proxy_handler_instance.async_log_success_event(
            _kwargs("anthropic-messages"), None, None, None
        )
    )

    assert "not kept: OSError" in caplog.text


def test_object_metadata_is_text_and_small() -> None:
    """GCS takes string metadata up to 8 KiB; the worker builds its row from it."""
    module = _module()
    record = module.build_record(_kwargs("anthropic-messages"))

    metadata = module.object_metadata(record)

    assert all(isinstance(v, str) for v in metadata.values())
    assert len(json.dumps(metadata)) < 8192
    assert metadata["status"] == "success" and metadata["model"] == "claude-haiku-5-5"


def test_saved_key_entry_prefix_matches_the_registry() -> None:
    """The callback has no ge-core; this pins its copy of the prefix."""
    assert _module().SAVED_KEY_ENTRY_PREFIX == SAVED_KEY_ENTRY_PREFIX


def test_object_metadata_emits_se_key_trace_timing_cache_and_error_fields() -> None:
    """SE key prefix, trace ids, timings, cache counts and error code reach GCS
    metadata across Anthropic, OpenAI, failure, disconnect and job-key calls."""
    module = _module()
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    anthro = _kwargs("anthropic-messages", headers={"traceparent": traceparent})
    anthro_usage = anthro["standard_logging_object"]["metadata"]["usage_object"]
    anthro_usage["cache_read_input_tokens"] = 128
    anthro_usage["cache_creation_input_tokens"] = 64
    anthro_meta = module.object_metadata(module.build_record(anthro))
    assert anthro_meta["se_key_prefix"] == "fdf8c44318fa"
    assert anthro_meta["trace_id"] == "a2c274e2-72ef-4abf-9477-b05367d5337c"
    assert anthro_meta["traceparent"] == traceparent
    assert anthro_meta["ended_at"] == "2026-11-11T02:22:20.459187Z"
    assert anthro_meta["cache_read_tokens"] == "128"
    assert anthro_meta["cache_write_tokens"] == "64"
    assert "first_token_at" not in anthro_meta and "error_code" not in anthro_meta

    oai = _kwargs("openai-responses-stream")
    oai_details = oai["standard_logging_object"]["metadata"]["usage_object"][
        "prompt_tokens_details"
    ]
    oai_details["cached_tokens"] = 42
    oai_details["cache_write_tokens"] = 7
    oai_meta = module.object_metadata(module.build_record(oai))
    assert oai_meta["se_key_prefix"] == "fdf8c44318fa"
    assert oai_meta["first_token_at"] == "2026-11-11T02:22:29.396284Z"
    assert oai_meta["ended_at"] == "2026-11-11T02:22:30.541509Z"
    assert oai_meta["cache_read_tokens"] == "42"
    assert oai_meta["cache_write_tokens"] == "7"

    dropped = module.object_metadata(
        module.build_record(_kwargs("anthropic-stream-client-disconnected"))
    )
    assert dropped["error_code"] == "499"
    assert dropped["cache_read_tokens"] == "0"
    assert dropped["cache_write_tokens"] == "0"

    failed = module.object_metadata(module.build_record(_kwargs("anthropic-bad-model")))
    assert failed["error_code"] == "404"
    assert "cache_read_tokens" not in failed and "cache_write_tokens" not in failed

    job_meta = module.object_metadata(
        module.build_record(
            _kwargs("openai-chat", auth={"user_id": "u-1", "job_id": "j-1"})
        )
    )
    assert "se_key_prefix" not in job_meta
    assert job_meta["cache_read_tokens"] == "0"
    assert job_meta["cache_write_tokens"] == "0"


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-traceparent",
        "00-" + "a" * 9000,
        "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",
    ],
    ids=["malformed", "oversized", "version-ff", "zero-trace-id", "zero-parent-id"],
)
def test_object_metadata_omits_malformed_or_oversized_traceparent(bad: str) -> None:
    """Only valid W3C traceparent headers enter GCS metadata, preventing oversized
    client headers from exceeding GCS's 8 KiB metadata limit."""
    module = _module()
    record = module.build_record(
        _kwargs("anthropic-messages", headers={"traceparent": bad})
    )
    meta = module.object_metadata(record)
    assert "traceparent" not in meta
    assert len(json.dumps(meta)) < 8192


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-trace-id",
        "x" * 9000,
        "0" * 32,
        "a2c274e2-72ef-4abf-9477-b05367d5337c-extra",
    ],
    ids=["malformed", "oversized", "zero-w3c-trace-id", "trailing-suffix"],
)
def test_object_metadata_omits_malformed_or_oversized_trace_id(bad: str) -> None:
    """Only LiteLLM's UUID or 32-hex W3C trace_id enters GCS metadata; the record body
    still keeps the raw value."""
    module = _module()
    kwargs = _kwargs("anthropic-messages")
    kwargs["standard_logging_object"]["trace_id"] = bad
    record = module.build_record(kwargs)
    meta = module.object_metadata(record)
    assert record["ids"]["trace_id"] == bad
    assert "trace_id" not in meta
    assert len(json.dumps(meta)) < 8192


@pytest.mark.parametrize(
    "good",
    [
        "a2c274e2-72ef-4abf-9477-b05367d5337c",
        "4bf92f3577b34da6a3ce929d0e0e4736",
    ],
    ids=["uuid", "w3c-32-hex"],
)
def test_object_metadata_keeps_valid_trace_id_shapes(good: str) -> None:
    """Canonical UUIDs and non-zero 32-hex W3C trace ids pass into GCS metadata."""
    module = _module()
    kwargs = _kwargs("anthropic-messages")
    kwargs["standard_logging_object"]["trace_id"] = good
    meta = module.object_metadata(module.build_record(kwargs))
    assert meta["trace_id"] == good
