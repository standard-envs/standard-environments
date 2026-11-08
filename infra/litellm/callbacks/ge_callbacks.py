"""LiteLLM callbacks GE runs inside its gateway."""

from litellm.exceptions import AuthenticationError
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.credential_accessor import CredentialAccessor

SERVED_BY_KEY = "served_by"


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


proxy_handler_instance = ServingProviderStamp()
