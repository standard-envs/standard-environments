"""LiteLLM callback that keeps each person's gateway call as one record in GCS."""

import asyncio
import gzip
import hashlib
import importlib
import json
import logging
import os
import re
from datetime import UTC, datetime

from ge_callbacks import (
    CLIENT_FIELDS,
    REWRITTEN_FIELDS,
    SE_KEY_MARK,
    SE_KEY_OWNER,
    ask_api_for_switch,
    read_saved_key,
)
from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger(__name__)

BUCKET_ENV = "GE_CALL_RECORDS_BUCKET"
RECORD_SCHEMA = "ge.gateway_call.v1"
#: The switch credential's one value; LiteLLM refuses a credential with none
#: (probe 2026-11-10).
RECORD_SWITCH = "ge_record_calls"
#: Pinned to `ge_core.models.saved_key_routes` by a test; this module has no ge-core.
SAVED_KEY_ENTRY_PREFIX = "ge-sk-"
RECORD_SWITCH_CREDENTIAL_PREFIX = "ge-rec-"
RECORD_SWITCH_OFF = "off"
#: The metadata `LiteLlmProxyClient.mint_virtual_key` puts on a job's key.
JOB_KEY_USER, JOB_KEY_JOB, JOB_KEY_TRIAL = "user_id", "job_id", "trial_id"
#: Client headers a record keeps; credentials and the hop token are never among them.
KEPT_HEADERS = (
    "user-agent",
    "anthropic-version",
    "anthropic-beta",
    "openai-beta",
    "x-claude-code-session-id",
    "x-claude-code-agent-id",
    "x-claude-code-parent-agent-id",
    "session-id",
    "thread-id",
    "traceparent",
    "baggage",
    "x-ge-saved-key",
    "x-ge-model",
    "x-ge-reasoning",
)
#: Where a call's session comes from, in order: Claude Code, then Codex.
SESSION_HEADERS = ("x-claude-code-session-id", "session-id", "thread-id")
#: Body fields LiteLLM or the hook add to a request; none of them came from the client.
ADDED_BODY_FIELDS = frozenset(
    {
        "api_key",
        "api_base",
        "litellm_credential_name",
        "litellm_call_id",
        "litellm_metadata",
        "litellm_session_id",
        "litellm_trace_id",
        "proxy_server_request",
        "secret_fields",
    }
)
#: LiteLLM's error code on a stream the client stopped reading (probe 2026-11-10).
CLIENT_DISCONNECTED = "499"
_UNSAFE_PATH = re.compile(r"[^A-Za-z0-9._-]")
_pending: set[asyncio.Task] = set()
_storage = None


def owner(auth: dict) -> dict | None:
    """Whose call this is, from its key's metadata; None for a key no person owns."""
    if auth.get(SE_KEY_MARK) and auth.get(SE_KEY_OWNER):
        return {
            "user_id": str(auth[SE_KEY_OWNER]),
            "key_kind": "se",
            "se_key": auth[SE_KEY_MARK],
        }
    if auth.get(JOB_KEY_USER) and auth.get(JOB_KEY_JOB):
        found = {
            "user_id": str(auth[JOB_KEY_USER]),
            "key_kind": "job",
            "job_id": auth[JOB_KEY_JOB],
        }
        if auth.get(JOB_KEY_TRIAL):
            found["trial_id"] = auth[JOB_KEY_TRIAL]
        return found
    return None


def served_model(model: str) -> str:
    """The model as the client named it, without the hook's saved-key entry prefix."""
    if model.startswith(SAVED_KEY_ENTRY_PREFIX) and "/" in model:
        return model.split("/", 1)[1]
    return model


def client_body(body: dict, client: object = None) -> dict:
    """The request body as the client sent it: what LiteLLM and the hook added goes,
    and *client*, the hook's copy of the fields it rewrote, comes back."""
    kept = {
        k: v
        for k, v in body.items()
        if k not in ADDED_BODY_FIELDS and not k.startswith("_litellm")
    }
    # Without litellm_metadata, `metadata` is LiteLLM's own, request headers included.
    if "litellm_metadata" not in body:
        kept.pop("metadata", None)
    if body.get("_litellm_strip_stream_usage"):
        kept.pop("stream_options", None)
    if isinstance(kept.get("model"), str):
        kept["model"] = served_model(kept["model"])
    if isinstance(client, dict):
        for field in REWRITTEN_FIELDS:
            kept.pop(field, None)
        kept.update(client)
    return kept


def _status(slo: dict) -> str:
    """success, failure, or client_disconnected, which LiteLLM logs as a success."""
    error = slo.get("error_information") or {}
    if str(error.get("error_code") or "") == CLIENT_DISCONNECTED:
        return "client_disconnected"
    return "success" if slo.get("status") == "success" else "failure"


def _iso(epoch: object) -> str | None:
    """An epoch-seconds value as UTC ISO 8601, or None."""
    if not isinstance(epoch, (int, float)):
        return None
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def build_record(kwargs: dict) -> dict | None:
    """One call's record from the fields LiteLLM hands a logger; None for a call no
    person owns."""
    slo = kwargs.get("standard_logging_object") or {}
    meta = slo.get("metadata") or {}
    who = owner(meta.get("user_api_key_auth_metadata") or {})
    if who is None:
        return None
    request = (kwargs.get("litellm_params") or {}).get("proxy_server_request") or {}
    headers = {str(k).lower(): v for k, v in (request.get("headers") or {}).items()}
    sent = request.get("body")
    body: dict = sent if isinstance(sent, dict) else {}
    if headers.get("x-ge-saved-key"):
        who["saved_key"] = headers["x-ge-saved-key"]
    started = request.get("arrival_time") or slo.get("startTime")
    ended = slo.get("endTime")
    status = _status(slo)
    error = slo.get("error_information") or {}
    usage = dict(meta.get("usage_object") or {})
    for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
        usage.setdefault(field, slo.get(field))
    return {
        "schema": RECORD_SCHEMA,
        "call_id": kwargs.get("litellm_call_id") or slo.get("litellm_call_id"),
        "ids": {
            "session": next(
                (headers[h] for h in SESSION_HEADERS if headers.get(h)), None
            ),
            "agent": headers.get("x-claude-code-agent-id"),
            "parent_agent": headers.get("x-claude-code-parent-agent-id"),
            "thread": headers.get("thread-id"),
            "trace_id": slo.get("trace_id"),
            "traceparent": headers.get("traceparent"),
        },
        "owner": who,
        "route": meta.get("user_api_key_request_route"),
        "call_type": slo.get("call_type"),
        "model": served_model(str(slo.get("model_group") or body.get("model") or "")),
        "provider": slo.get("custom_llm_provider"),
        "stream": bool(kwargs.get("stream")),
        "status": status,
        "error": None
        if status == "success"
        else {
            "code": error.get("error_code"),
            "class": error.get("error_class"),
            "message": error.get("error_message") or slo.get("error_str"),
        },
        "started_at": _iso(started),
        "first_token_at": _iso(slo.get("completionStartTime"))
        if kwargs.get("stream")
        else None,
        "ended_at": _iso(ended),
        "duration_ms": round((ended - started) * 1000)
        if isinstance(started, (int, float)) and isinstance(ended, (int, float))
        else None,
        "usage": usage,
        "cost_usd": slo.get("response_cost"),
        "request": {
            "headers": {h: headers[h] for h in KEPT_HEADERS if headers.get(h)},
            "body": client_body(body, request.get(CLIENT_FIELDS)),
        },
        "response": slo.get("response"),
    }


def object_name(record: dict) -> str:
    """Where a record is kept: by owner and session, named by start and call id."""
    owner_id = _UNSAFE_PATH.sub("_", record["owner"]["user_id"])
    started = record["started_at"] or "unknown"
    session = record["ids"]["session"]
    if session:
        group = _UNSAFE_PATH.sub("_", str(session))[:128]
    elif record["owner"].get("trial_id"):
        group = f"trial-{record['owner']['trial_id']}"
    elif record["owner"].get("job_id"):
        group = f"job-{record['owner']['job_id']}"
    else:
        group = f"none/{started[:10]}"
    stamp = _UNSAFE_PATH.sub("", started.replace(":", "").replace("-", ""))
    call = _UNSAFE_PATH.sub("_", str(record["call_id"]))
    return f"users/{owner_id}/sessions/{group}/{stamp}-{call}.json.gz"


_TRACE_ID = re.compile(
    r"(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|(?!0{32})[0-9a-f]{32})",
    re.IGNORECASE,
)
_TRACEPARENT = re.compile(
    r"(?!ff)[0-9a-f]{2}-(?!0{32})[0-9a-f]{32}-(?!0{16})[0-9a-f]{16}-[0-9a-f]{2}"
)


def _trace_id(value: object) -> str | None:
    """*value* when it matches a UUID or non-zero 32-hex W3C trace id, else None."""
    if isinstance(value, str) and _TRACE_ID.fullmatch(value):
        return value
    return None


def _traceparent(value: object) -> str | None:
    """*value* when it matches W3C Trace Context `traceparent`, else None."""
    if isinstance(value, str) and _TRACEPARENT.fullmatch(value):
        return value
    return None


def _nonnegative_int(value: object) -> int | None:
    """*value* when it is a non-negative integer (not a bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _usage_count(
    usage: dict, top_key: str, detail_keys: tuple[str, ...] = ()
) -> int | None:
    """First reported count in *usage[top_key]* or `usage['prompt_tokens_details']`."""
    if (found := _nonnegative_int(usage.get(top_key))) is not None:
        return found
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        return None
    for key in detail_keys:
        if (found := _nonnegative_int(details.get(key))) is not None:
            return found
    return None


def object_metadata(record: dict) -> dict[str, str]:
    """The fields the record table is built from, as GCS object metadata."""
    # GCS caps metadata at 8 KiB. Only the transcript row and minted_at use the record.
    # The 2026-11-24 search found no upload rejections in two weeks of production logs.
    usage = record["usage"]
    error = record.get("error")
    fields = {
        "call_id": record["call_id"],
        "user_id": record["owner"]["user_id"],
        "key_kind": record["owner"]["key_kind"],
        "se_key_prefix": record["owner"].get("se_key"),
        "job_id": record["owner"].get("job_id"),
        "trial_id": record["owner"].get("trial_id"),
        "saved_key": record["owner"].get("saved_key"),
        "session": record["ids"]["session"],
        "agent": record["ids"]["agent"],
        "parent_agent": record["ids"]["parent_agent"],
        "trace_id": _trace_id(record["ids"].get("trace_id")),
        "traceparent": _traceparent(record["ids"].get("traceparent")),
        "model": record["model"],
        "provider": record["provider"],
        "status": record["status"],
        "error_code": error.get("code") if isinstance(error, dict) else None,
        "started_at": record["started_at"],
        "first_token_at": record.get("first_token_at"),
        "ended_at": record.get("ended_at"),
        "duration_ms": record["duration_ms"],
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "cache_read_tokens": _usage_count(
            usage, "cache_read_input_tokens", ("cached_tokens",)
        ),
        "cache_write_tokens": _usage_count(
            usage,
            "cache_creation_input_tokens",
            ("cache_write_tokens", "cache_creation_tokens"),
        ),
        "cost_usd": record["cost_usd"],
    }
    return {k: str(v) for k, v in fields.items() if v not in (None, "")}


def encode(record: dict, provider_key: object) -> bytes:
    """The record as JSON, the provider key's value cut wherever it shows; taken on the
    loop, as the record still shares LiteLLM's objects."""
    text = json.dumps(record, default=str, separators=(",", ":"))
    if isinstance(provider_key, str) and len(provider_key) >= 8:
        text = text.replace(provider_key, "<redacted>")
    return text.encode()


def record_switch_credential_name(user_id: str) -> str:
    """LiteLLM's name for the credential holding *user_id*'s call-record switch."""
    digest = hashlib.sha256(user_id.encode()).hexdigest()[:32]
    return f"{RECORD_SWITCH_CREDENTIAL_PREFIX}{digest}"


async def recording_on(user_id: str) -> bool:
    """Whether *user_id* keeps records, read from LiteLLM's database on every call as
    saved keys are, so a change counts once the worker has written it."""
    name = record_switch_credential_name(user_id)
    held = await read_saved_key(name)
    if held is None:
        # A new gateway's database lacks it, so the API writes it from the owner's row,
        # as for a saved key's first use; an unknown switch never records.
        # Reviews, shown invalid: a record lost while the API cannot answer is meant,
        # since an unknown switch may be an opt-out. No in-process memo of the ask (Code
        # rule 13): after one 204 the credential exists, so later calls do not ask.
        if await ask_api_for_switch(user_id) != 204:
            return False
        held = await read_saved_key(name)
    return held is not None and held[0].get(RECORD_SWITCH) != RECORD_SWITCH_OFF


def _store(bucket: str, name: str, text: bytes, metadata: dict[str, str]) -> None:
    """Gzip and upload in a worker thread: gzip took ~16 ms of a 1 MB record's
    ~19 ms loop stall (measured 2026-11-10), JSON ~1 ms."""
    _upload(bucket, name, gzip.compress(text), metadata)


def _upload(bucket: str, name: str, data: bytes, metadata: dict[str, str]) -> None:
    """Create the object; a name already taken is left as it is."""
    # No retry of our own (review 2026-11-10): the LiteLLM image's google-cloud-storage
    # 3.10.1 retries 429 and 5xx on upload for 120 s by default.
    global _storage
    if _storage is None:
        # google.cloud.storage is in the LiteLLM image (probe 2026-11-10); GE's own
        # venv need not have it.
        _storage = importlib.import_module("google.cloud.storage").Client()
    blob = _storage.bucket(bucket).blob(name)
    blob.metadata = metadata
    blob.content_encoding = "gzip"
    blob.upload_from_string(
        data, content_type="application/json", if_generation_match=0
    )


async def keep(record: dict, provider_key: object) -> None:
    """Write one record unless its owner's switch is off or unknown; failures log."""
    bucket = os.environ.get(BUCKET_ENV, "")
    if not bucket:
        return
    try:
        if not await recording_on(record["owner"]["user_id"]):
            return
        text = encode(record, provider_key)
        await asyncio.to_thread(
            _store, bucket, object_name(record), text, object_metadata(record)
        )
    except Exception as exc:  # noqa: BLE001 - a lost record must never fail the call
        logger.warning(
            "call record %s not kept: %s", record.get("call_id"), type(exc).__name__
        )


class CallRecords(CustomLogger):
    """Keeps a record of each owned call, success and failure, off the response path."""

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        """Write the finished call's record; LiteLLM runs this after answering."""
        record = build_record(kwargs)
        if record is not None:
            await keep(record, kwargs.get("api_key"))

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        """Build the record now and write it in the background: this hook runs before
        the error reaches the client, and a retry may change kwargs."""
        record = build_record(kwargs)
        if record is None:
            return
        # No queue or quota (review 2026-11-11): a cap needs a measured reason, and each
        # write is one upload on the default thread pool, which bounds its threads.
        task = asyncio.create_task(keep(record, kwargs.get("api_key")))
        _pending.add(task)
        task.add_done_callback(_pending.discard)


proxy_handler_instance = CallRecords()
