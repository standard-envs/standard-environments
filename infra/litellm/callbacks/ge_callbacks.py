"""LiteLLM callbacks GE runs inside its gateway."""

import copy
import hashlib
import json
import logging
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path

import httpx
import litellm
from fastapi import HTTPException
from litellm.exceptions import AuthenticationError

# The gateway and its tests share the pinned LiteLLM cache-control helpers.
from litellm.integrations.anthropic_cache_control_hook import (
    CACHE_BREAKPOINT_KEYS,
    MAX_CACHE_CONTROL_BLOCKS,
    AnthropicCacheControlHook,
)
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.credential_accessor import CredentialAccessor

logger = logging.getLogger(__name__)

SERVED_BY_KEY = "served_by"
#: Metadata an SE key's LiteLLM key carries (`mint_se_key`): its owner, and its mark.
SE_KEY_OWNER = "ge_user_id"
SE_KEY_MARK = "ge_se_key"
#: Pinned to `ge_core.models.saved_key_routes` by a test; this module has no ge-core.
SAVED_KEY_CREDENTIAL_PREFIX = "ge-sk-cred-"
REVOKED_CREDENTIAL_VALUE = "ge-revoked"
SAVED_KEY_NAME = re.compile(r"[a-z0-9_]+")
URL_REASONING_LEVELS = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
)
#: A call's own reasoning fields, replaced when its address names a level.
_OWN_REASONING_FIELDS = ("reasoning", "thinking", "reasoning_effort")
#: The per-call field telling LiteLLM where to add cache markers to an unmarked request.
INJECTION_POINTS = "cache_control_injection_points"
#: What the saved-key rewrite may change; the call record keeps the client's own values.
REWRITTEN_FIELDS = ("model", *_OWN_REASONING_FIELDS, "output_config", INJECTION_POINTS)
#: Call types whose request LiteLLM marks from injection points; on any other, the
#: field reached the provider as sent (embeddings, wire check 2026-11-11).
MARKED_CALL_TYPES = frozenset({"acompletion", "anthropic_messages", "aresponses"})
#: Call types the fill marks; LiteLLM's Responses layer never stands its points down
#: (probe 2026-11-20, LiteLLM 1.100.4), so `aresponses` already gets an end marker.
FILLED_CALL_TYPES = MARKED_CALL_TYPES - {"aresponses"}
#: The marker LiteLLM's own last-message point adds; the gateway sets no TTL override.
END_MARKER = {"type": "ephemeral"}
#: Per provider API origin (a saved key's `api_base`): ge-core's cache marker rule and
#: `one_system_message` flag; `scripts/gateway_cache_rules.py` writes the file.
# No catalog vendor reaches this hook, as an own-key login passes none.
CACHE_RULES: dict[str, dict] = json.loads(
    Path(__file__).with_name("ge_cache_rules.json").read_text(encoding="utf-8")
)
#: Where on `proxy_server_request` they are kept; LiteLLM sends it to no provider.
CLIENT_FIELDS = "ge_client_fields"
#: Roles a one-system-message provider takes only as that single leading message.
INSTRUCTION_ROLES = frozenset({"system", "developer"})


class ServingProviderStamp(CustomLogger):
    """Stamp the serving provider onto spend-log metadata before the row is written."""

    async def async_logging_hook(self, kwargs, result, call_type):
        """Stamp the observed provider and drop a caller-supplied served_by."""
        provider = getattr(result, "provider", None)
        observed = (
            provider if isinstance(provider, str) and 0 < len(provider) <= 100 else None
        )
        lp = kwargs.get("litellm_params") or {}
        for container in ("metadata", "litellm_metadata"):
            md = lp.get(container)
            if not isinstance(md, dict):
                continue
            raw = md.get("spend_logs_metadata") or {}
            meta = dict(raw) if isinstance(raw, dict) else {}
            forged = SERVED_BY_KEY in meta
            meta.pop(SERVED_BY_KEY, None)
            if observed is not None:
                meta[SERVED_BY_KEY] = observed
            if observed is not None or forged:
                md["spend_logs_metadata"] = meta
        return kwargs, result

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        """Drop a caller's credential name, which lets any key spend another's (proof
        2026-11-09), then serve an SE key call from the saved key its address names."""
        data.pop("litellm_credential_name", None)
        metadata = getattr(user_api_key_dict, "metadata", None) or {}
        if not metadata.get(SE_KEY_MARK):
            return data
        headers = (data.get("proxy_server_request") or {}).get("headers") or {}
        await _serve_from_saved_key(
            data, str(metadata.get(SE_KEY_OWNER) or ""), headers, call_type
        )
        return data

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        """Refuse a call whose named credential holds no key (LiteLLM would use the
        gateway's own key; proof 2026-11-08, finding 2), then fill its end marker."""
        name = kwargs.get("litellm_credential_name")
        if name and not CredentialAccessor.get_credential_values(name).get("api_key"):
            raise AuthenticationError(
                message="this key's saved credential is gone",
                llm_provider="ge-gateway",
                model=str(kwargs.get("model")),
            )
        return one_system_message(fill_end_marker(kwargs, call_type), call_type)


def saved_key_credential_name(user_id: str, name: str) -> str:
    """The credential holding *user_id*'s saved key *name*, as ge-core names it."""
    digest = hashlib.sha256(f"{user_id}/{name}".encode()).hexdigest()[:32]
    return f"{SAVED_KEY_CREDENTIAL_PREFIX}{digest}"


# No in-process cache of a read or a refusal, by the no-memory-cache rule: every call
# here carries a valid SE key, so a name it lacks costs that caller one API read.
async def read_saved_key(name: str) -> tuple[dict, dict] | None:
    """One credential's values and info from LiteLLM's own database, read on every
    call so an edit or revoke on any instance counts at once (probe 2026-11-10)."""
    from litellm.proxy.proxy_server import prisma_client, proxy_config
    from litellm.repositories.credentials_repository import CredentialsRepository

    if prisma_client is None:
        return None
    row = await CredentialsRepository(prisma_client).find_by_name(name)
    if row is None:
        return None
    item = proxy_config.decrypt_credentials(row)
    return dict(item.credential_values or {}), dict(item.credential_info or {})


async def _ask_api(path: str, body: dict, what: str) -> int:
    """POST one ask to the API's `/internal/gateway/<path>`; returns its status, or
    503 when it cannot be reached. *what* names the ask in its log lines."""
    url = os.environ.get("GE_GATEWAY_API_URL", "").rstrip("/")
    token = os.environ.get("GE_GATEWAY_API_TOKEN", "")
    if not url or not token:
        logger.warning("%s: the API's URL or token is unset", what)
        return 503
    try:
        # Deployed, GE_GATEWAY_API_URL is an https URL (`api_base_url` in
        # infra/litellm/gcp/poc.auto.tfvars). The local dev stack sets its web origin,
        # such as http://localhost:3090/api (isolated-worktree-dev-stack.md), where the
        # token stays on the machine, so this call needs no scheme check.
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{url}/internal/gateway/{path}",
                headers={"x-ge-gateway-token": token},
                json=body,
            )
    except httpx.HTTPError as exc:
        logger.warning("%s: %s", what, type(exc).__name__)
        return 503
    if response.status_code != 204:
        # The caller gets 403 or "try again"; only this log names a wrong token or URL.
        logger.warning("%s: the API answered %d", what, response.status_code)
    return response.status_code


async def ask_api_to_hold(user_id: str, name: str) -> int:
    """Ask the API to copy this saved key from the vault into LiteLLM, as tasks do on
    first use; returns its status, or 503 when it cannot be reached."""
    body = {"user_id": user_id, "name": name}
    return await _ask_api("saved-keys", body, f"first use of saved key {name!r}")


async def ask_api_for_switch(user_id: str) -> int:
    """Ask the API to write *user_id*'s call-record switch from their row into
    LiteLLM; returns its status, or 503 when it cannot be reached."""
    body = {"user_id": user_id}
    return await _ask_api("record-switch", body, f"record switch of {user_id!r}")


def _live(held: tuple[dict, dict] | None) -> bool:
    """Whether a read credential holds a usable key and its catch-all entry."""
    if held is None:
        return False
    values, info = held
    key = values.get("api_key")
    return bool(key) and key != REVOKED_CREDENTIAL_VALUE and bool(info.get("ge_entry"))


def cache_points(rule: dict | None, model: str) -> list[dict] | None:
    """The cache markers *rule* gives *model*, as ge-core's `cache_control_points` does
    for a task on the same model; None for a model it leaves unmarked."""
    if rule is None:
        return None
    marked = any(fnmatchcase(model, glob) for glob in rule["models"])
    prefix = rule["price_rows"]
    if not marked and prefix:
        # LiteLLM adds a row to its router and to this cost map in one call, so a row
        # missing here is not served either; the model then goes unmarked.
        row = litellm.model_cost.get(f"{prefix}{model}") or {}
        marked = row.get("cache_creation_input_token_cost") is not None
    if not marked:
        return None
    for glob, points in rule["points"]:
        if fnmatchcase(model, glob):
            return [dict(point) for point in points]
    return [dict(point) for point in rule["default"]]


def _marked(item: object) -> bool:
    """Whether a message, block or tool holds a cache marker, as LiteLLM counts one."""
    return isinstance(item, dict) and any(
        item.get(key) is not None for key in CACHE_BREAKPOINT_KEYS
    )


def _call_marked(call: object) -> bool:
    """Whether a tool call carries its own cache_control; LiteLLM reads no other key
    there, and a marker on its function is the tool's arguments."""
    return isinstance(call, dict) and call.get("cache_control") is not None


def _markers_in(node: object) -> int:
    """Markers on messages, blocks, tools and tool calls in *node*, `content` and
    `function` too; a schema, a tool input or a tool call's arguments are not read."""
    count, pending = 0, [node]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            count += _marked(item)
            pending.extend((item.get("content"), item.get("function")))
            # A tool call's own marker only. Its `function` holds the tool's
            # arguments, and `function_call` never reaches the provider.
            calls = item.get("tool_calls")
            if isinstance(calls, list):
                count += sum(_call_marked(call) for call in calls)
        elif isinstance(item, list):
            pending.extend(item)
    return count


def _marked_end(message: object) -> object:
    """*message* with a marker on its last block, as a new dict; the same object when
    it holds a marker anywhere or has no block to carry one."""
    # LiteLLM's own end pass marks the last block of any type and none when any block is
    # marked (probe 2026-11-20, 1.100.4); a blank string would make a blank text part.
    if not isinstance(message, dict) or _markers_in(message):
        return message
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        end = {"type": "text", "text": content, "cache_control": dict(END_MARKER)}
        return {**message, "content": [end]}
    if isinstance(content, list) and content and isinstance(content[-1], dict):
        end = {**content[-1], "cache_control": dict(END_MARKER)}
        return {**message, "content": [*content[:-1], end]}
    return message


def fill_end_marker(kwargs: dict, call_type: object) -> dict:
    """Keep client cache points and fill an eligible chat or Messages call's end."""
    messages = kwargs.get("messages")
    points = kwargs.get(INJECTION_POINTS)
    if (
        call_type not in FILLED_CALL_TYPES
        or not points
        or not isinstance(messages, list)
    ):
        return kwargs
    count_external = (
        AnthropicCacheControlHook.count_external_cache_breakpoints_on_messages_route
        if call_type == "anthropic_messages"
        else AnthropicCacheControlHook.count_external_cache_breakpoints
    )
    held = _markers_in([messages, kwargs.get("system")]) + count_external(
        kwargs.get("tools"), kwargs.get("cache_control"), kwargs
    )
    if not held:
        return kwargs
    # LiteLLM 1.109 applies configured points even on client-marked requests.
    # Keep the client's selection and let only the gateway's end fill add a point.
    kwargs = {key: value for key, value in kwargs.items() if key != INJECTION_POINTS}
    if not any(
        isinstance(point, dict)
        and point.get("location") == "message"
        and point.get("index") == -1
        for point in points
    ):
        return kwargs
    if not any(
        isinstance(m, dict) and m.get("role") == "assistant" for m in messages[:-1]
    ):
        return kwargs
    # LiteLLM's own judgment of the marker key; OpenAI's dialect is not `cache_control`.
    if AnthropicCacheControlHook.targets_openai_prompt_cache_breakpoint(
        kwargs.get("model"),
        kwargs.get("custom_llm_provider"),
        kwargs.get("api_base") or kwargs.get("base_url"),
        kwargs.get("prompt_cache_options"),
    ):
        return kwargs
    if held >= MAX_CACHE_CONTROL_BLOCKS:
        return kwargs
    end = _marked_end(messages[-1])
    if end is messages[-1]:
        return kwargs
    return {**kwargs, "messages": [*messages[:-1], end]}


def _text_parts(content: object, kind: str) -> list:
    """*content* as a list of parts, a plain string becoming one part of *kind*."""
    if isinstance(content, str):
        return [{"type": kind, "text": content}] if content else []
    return list(content) if isinstance(content, list) else []


def _instruction(item: object) -> bool:
    """Whether *item* is a system or developer message; other item types that carry a
    role, such as a Responses `additional_tools` item, are not messages."""
    return (
        isinstance(item, dict)
        and item.get("type", "message") == "message"
        and item.get("role") in INSTRUCTION_ROLES
    )


def one_system_message(kwargs: dict, call_type: object) -> dict:
    """For a provider that takes one system message, fold the leading system and
    developer messages and `instructions` into it; later ones go as user turns."""
    rule = CACHE_RULES.get(str(kwargs.get("api_base") or "")) or {}
    responses = call_type == "aresponses"
    field, kind = ("input", "input_text") if responses else ("messages", "text")
    items = kwargs.get(field)
    # String `input` holds no system or developer message, and `instructions` alone is
    # the one system message Gradiated takes (replay 2026-12-20 got a 200): sent as is.
    if not rule.get("one_system_message") or not isinstance(items, list):
        return kwargs
    lead = 0
    while lead < len(items) and _instruction(items[lead]):
        lead += 1
    instructions = kwargs.get("instructions") if responses else None
    roles = [item["role"] for item in items[:lead]]
    nothing_to_fold = not instructions and roles in ([], ["system"])
    if nothing_to_fold and not any(_instruction(item) for item in items[lead:]):
        return kwargs
    parts = _text_parts(instructions, kind)
    for message in items[:lead]:
        parts.extend(_text_parts(message.get("content"), kind))
    later = [
        {**item, "role": "user"} if _instruction(item) else item
        for item in items[lead:]
    ]
    head = {"role": "system", "content": parts}
    if responses:
        head = {"type": "message", **head}
    out = {key: value for key, value in kwargs.items() if key != "instructions"}
    out[field] = [head, *later] if parts else later
    return out


async def _serve_from_saved_key(
    data: dict, owner: str, headers, call_type: str
) -> None:
    """Point this call at the owner's saved key, with the address's model, level and
    cache markers; an SE key call that names none, or one that is gone, is refused."""
    name = headers.get("x-ge-saved-key") or ""
    if not owner or not SAVED_KEY_NAME.fullmatch(name):
        raise HTTPException(403, "an SE key call must name a saved key: /k/<name>/...")
    credential = saved_key_credential_name(owner, name)
    held = await read_saved_key(credential)
    # No per-call expiry check (review 2026-11-10): no UI or CLI sets an expiry on a
    # saved API key and production holds none; first use refuses an expired one.
    if not _live(held):
        # Missing, or blanked by a revoke: a key saved since under this name is held
        # by the API the same way a first use is.
        status = await ask_api_to_hold(owner, name)
        if status == 404:
            raise HTTPException(403, f"no saved API key is named {name!r}")
        if status != 204:
            raise HTTPException(503, f"saved key {name!r} is unreachable; try again")
        held = await read_saved_key(credential)
    if held is None or not _live(held):
        raise HTTPException(403, f"saved key {name!r} is revoked")
    values, info = held
    key, entry = values["api_key"], info["ge_entry"]
    model = headers.get("x-ge-model") or str(data.get("model") or "")
    if not model:
        raise HTTPException(400, "name a model in the request or the address")
    request = data.get("proxy_server_request")
    if isinstance(request, dict):
        # LiteLLM logs the body as this hook leaves it (body snapshot refresh).
        request[CLIENT_FIELDS] = copy.deepcopy(
            {field: data[field] for field in REWRITTEN_FIELDS if field in data}
        )
    data["model"] = f"{entry}/{model}"
    # A client cannot redirect this key. LiteLLM 1.109.0 refuses a body's api_base or
    # base_url at auth (`_BANNED_REQUEST_BODY_PARAMS`), before this hook runs, and
    # infra/litellm sets neither opt-in (`allow_client_side_credentials`, a model's
    # `configurable_clientside_auth_params`), so the credential's api_base is used.
    data["api_key"] = key
    data["api_base"] = values.get("api_base")
    if call_type in MARKED_CALL_TYPES and INJECTION_POINTS not in data:
        points = cache_points(CACHE_RULES.get(values.get("api_base") or ""), model)
        if points:
            data[INJECTION_POINTS] = points
    level = headers.get("x-ge-reasoning")
    if level in URL_REASONING_LEVELS:
        for field in _OWN_REASONING_FIELDS:
            data.pop(field, None)
        config = data.get("output_config")
        if isinstance(config, dict):
            config.pop("effort", None)
            if not config:
                data.pop("output_config")
        # One field: LiteLLM's model map writes each provider's own (probe 2026-11-10).
        data["reasoning_effort"] = level


# Production had zero job or plugin gateway routes for API proxies on
# 2026-12-14. No running client needed the old /ge-cli forwarder at cutover.
proxy_handler_instance = ServingProviderStamp()
