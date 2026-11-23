"""Validation shared by gateway configuration and its clients."""

from urllib.parse import urlsplit


class GatewayUrlUserinfoError(RuntimeError):
    """A gateway address contains credentials in its authority."""


def reject_gateway_url_userinfo(url: str, *, setting: str = "Gateway URL") -> None:
    """Refuse userinfo without including the address in the error."""
    value = url.strip()
    try:
        authority = urlsplit(value).netloc
    except ValueError:
        # An invalid IPv6 host can make urlsplit fail before it exposes userinfo.
        remainder = value[2:] if value.startswith("//") else value.partition("://")[2]
        authority = remainder.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in authority:
        raise GatewayUrlUserinfoError(f"{setting} must not contain userinfo")
