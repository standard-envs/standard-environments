"""LiteLLM callbacks GE runs inside its gateway."""

import copy
import hashlib
import logging
import os
import re
from fnmatch import fnmatchcase

import httpx
import litellm
from fastapi import HTTPException
from litellm.exceptions import AuthenticationError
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
_SYSTEM_POINT = {"location": "message", "role": "system"}
_LAST_POINT = {"location": "message", "index": -1}
#: ge-core's cache marker rule per provider API origin, the `api_base` a saved key's
#: credential holds; this module has no ge-core, so a test pins every row to it.
# Review 2026-11-11: no vendor signal here, as an own-key login passes none; the live
# CheaperInference catalog (577 rows) had no model marked only by its vendor.
CACHE_RULES: dict[str, dict] = {
    "https://api.anthropic.com": {"models": ("claude-*",)},
    "https://api.cheaperinference.com/v1": {
        "models": ("claude-*", "qwen3.5-flash", "qwen3.7-flash"),
    },
    "https://openrouter.ai/api/v1": {
        "models": ("anthropic/*",),
        "price_rows": "openrouter/",
        "points": (("google/*", (_SYSTEM_POINT,)),),
    },
}
#: Where on `proxy_server_request` they are kept; LiteLLM sends it to no provider.
CLIENT_FIELDS = "ge_client_fields"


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
        """Refuse a call whose named credential holds no key: LiteLLM would otherwise
        fall back to this gateway's own provider key (proof 2026-11-08, finding 2)."""
        name = kwargs.get("litellm_credential_name")
        if name and not CredentialAccessor.get_credential_values(name).get("api_key"):
            raise AuthenticationError(
                message="this key's saved credential is gone",
                llm_provider="ge-gateway",
                model=str(kwargs.get("model")),
            )
        return kwargs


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


async def ask_api_to_hold(user_id: str, name: str) -> int:
    """Ask the API to copy this saved key from the vault into LiteLLM, as tasks do on
    first use; returns its status, or 503 when it cannot be reached."""
    url = os.environ.get("GE_GATEWAY_API_URL", "").rstrip("/")
    token = os.environ.get("GE_GATEWAY_API_TOKEN", "")
    if not url or not token:
        logger.warning(
            "first use of saved key %r: the API's URL or token is unset", name
        )
        return 503
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{url}/internal/gateway/saved-keys",
                headers={"x-ge-gateway-token": token},
                json={"user_id": user_id, "name": name},
            )
    except httpx.HTTPError as exc:
        logger.warning("first use of saved key %r: %s", name, type(exc).__name__)
        return 503
    if response.status_code != 204:
        # The caller gets 403 or "try again"; only this log names a wrong token or URL.
        logger.warning(
            "first use of saved key %r: the API answered %d", name, response.status_code
        )
    return response.status_code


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
    marked = any(fnmatchcase(model, glob) for glob in rule.get("models", ()))
    prefix = rule.get("price_rows")
    if not marked and prefix:
        # Review 2026-11-11: LiteLLM adds a row to its router and to this cost map in
        # one call, so a row missing here is not served either; the model then goes
        # unmarked, as every saved-key call did before.
        row = litellm.model_cost.get(f"{prefix}{model}") or {}
        marked = row.get("cache_creation_input_token_cost") is not None
    if not marked:
        return None
    for glob, points in rule.get("points", ()):
        if fnmatchcase(model, glob):
            return [dict(point) for point in points]
    return [dict(_SYSTEM_POINT), dict(_LAST_POINT)]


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


proxy_handler_instance = ServingProviderStamp()
