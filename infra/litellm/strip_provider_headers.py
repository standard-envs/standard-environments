"""Drop headers LiteLLM would otherwise copy upstream with client-header forwarding."""

from collections.abc import MutableMapping

from litellm.integrations.custom_logger import CustomLogger

# The facade sends these to LiteLLM. Forwarding every x-* header would make
# them new provider headers; neither was one before that flag.
_NOT_FOR_PROVIDER = frozenset({"x-serverless-authorization", "x-request-id"})


def drop_headers_not_for_provider(headers: MutableMapping[str, str]) -> None:
    """Remove the Cloud Run hop token and x-request-id from provider headers."""
    for name in [name for name in headers if name.lower() in _NOT_FOR_PROVIDER]:
        del headers[name]


class ProviderHeaderFilter(CustomLogger):
    """Strips the hop token and x-request-id before the provider call."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        """Drop headers that must not leave LiteLLM for a provider."""
        headers = data.get("headers")
        if isinstance(headers, MutableMapping):
            drop_headers_not_for_provider(headers)
        return data


handler = ProviderHeaderFilter()
