"""LiteLLM callbacks GE runs inside its gateway."""

from litellm.integrations.custom_logger import CustomLogger

SERVED_BY_KEY = "served_by"


class ServingProviderStamp(CustomLogger):
    """Stamp the serving provider onto spend-log metadata before the row is written."""

    async def async_logging_hook(self, kwargs, result, call_type):
        """Write served_by into both metadata dicts before the row is built."""
        provider = getattr(result, "provider", None)
        if isinstance(provider, str) and 0 < len(provider) <= 100:
            lp = kwargs.get("litellm_params") or {}
            for container in ("metadata", "litellm_metadata"):
                md = lp.get(container)
                if isinstance(md, dict):
                    md["spend_logs_metadata"] = {
                        **(md.get("spend_logs_metadata") or {}),
                        SERVED_BY_KEY: provider,
                    }
        return kwargs, result


proxy_handler_instance = ServingProviderStamp()
