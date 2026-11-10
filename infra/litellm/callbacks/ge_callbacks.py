"""LiteLLM callbacks GE runs inside its gateway."""

from litellm.exceptions import AuthenticationError, BadRequestError
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.credential_accessor import CredentialAccessor

SERVED_BY_KEY = "served_by"
#: How every entry one SE key opens is named; `SavedKeyRoute.entries` writes them.
SAVED_KEY_ENTRY_PREFIX = "ge-se-"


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
        """Drop a caller's credential name: LiteLLM spends whichever credential the body
        names, so any key allowed a model could spend another's (proof 2026-11-09)."""
        data.pop("litellm_credential_name", None)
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

    async def async_filter_deployments(
        self,
        model,
        healthy_deployments,
        messages,
        request_kwargs=None,
        parent_otel_span=None,
    ):
        """Drop saved-key entries already deleted: LiteLLM's wildcard list keeps them
        until a restart, so a reused name would split calls between old and new."""
        from litellm.proxy.proxy_server import llm_router

        if llm_router is None:
            return healthy_deployments
        live = llm_router.model_id_to_deployment_index_map
        kept = [
            row
            for row in healthy_deployments
            if not _deleted_saved_key_entry(row, live)
        ]
        if healthy_deployments and not kept:
            # An empty list is LiteLLM's retryable 429; this name will not come back.
            raise BadRequestError(
                message="no saved key has this name",
                model=model,
                llm_provider="ge-gateway",
            )
        return kept


def _deleted_saved_key_entry(row, live) -> bool:
    """True for an entry of this feature the router no longer holds."""
    entry_id = str((row.get("model_info") or {}).get("id") or "")
    return entry_id.startswith(SAVED_KEY_ENTRY_PREFIX) and entry_id not in live


proxy_handler_instance = ServingProviderStamp()
