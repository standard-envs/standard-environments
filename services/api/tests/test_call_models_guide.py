"""The API keys guide says how to call models, as the gateway code does it."""

from __future__ import annotations

import re
from pathlib import Path
from uuid import UUID

from ge_api.routers.settings import SE_KEY_PLACEHOLDER
from ge_api.services.docs_seed import load_seed_guides
from ge_core.models.saved_key_routes import (
    SE_KEY_PREFIX,
    URL_REASONING_LEVELS,
    saved_key_providers,
    saved_key_route,
)
from ge_core.ports.gateway_route import GatewayProtocol

# Review note: the guide is a checked-in seed, so it names the production gateway as the
# guide on main already did; each install's Credentials lines show its own host.
GATEWAY = "https://gateway.standardenvs.com"
NAME = "<saved key name>"
ROOT = Path(__file__).resolve().parents[3]
#: What the front door and the LiteLLM hook answer, which the guide quotes.
REFUSALS = (
    "An SE key is required",
    "an SE key call must name a saved key",
    "no saved API key is named",
    "is revoked",
    "name a model in the request or the address",
    "is unreachable; try again",
    "Not found",
)


def _guide() -> dict:
    """The checked-in API keys guide."""
    return next(g for g in load_seed_guides() if g["slug"] == "settings-api-keys")


def _texts(content) -> list[str]:
    """Every run of text under one block's content, table cells and links included."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, dict):
        return [
            t
            for row in content.get("rows", [])
            for c in row["cells"]
            for t in _texts(c["content"])
        ]
    return [
        t
        for item in content
        for t in (
            [item["text"]]
            if item["type"] == "text"
            else _texts(item.get("content", []))
        )
    ]


def _section(heading_id: str) -> list[dict]:
    """The blocks from one heading to the next of its level or higher."""
    blocks = _guide()["blocks"]
    start = next(i for i, b in enumerate(blocks) if b["id"] == heading_id)
    level = blocks[start]["props"]["level"]
    end = next(
        (
            i
            for i, b in enumerate(blocks[start + 1 :], start + 1)
            if b["type"] == "heading" and b["props"]["level"] <= level
        ),
        len(blocks),
    )
    return blocks[start:end]


def _code(blocks: list[dict]) -> str:
    """The code blocks of a section, joined."""
    return "\n".join(
        t for b in blocks if b["type"] == "codeBlock" for t in _texts(b["content"])
    )


def _prose(blocks: list[dict]) -> str:
    """The text of a section outside its code blocks, joined."""
    return "\n".join(
        t for b in blocks if b["type"] != "codeBlock" for t in _texts(b["content"])
    )


def test_the_guide_shows_the_lines_each_protocol_gets() -> None:
    """The lines Credentials shows a saved key are the lines the guide says to set."""
    code = _code(_section("settings-api-keys-call-models"))
    protocols = set()
    for provider in saved_key_providers():
        route = saved_key_route(UUID(int=0), provider)
        assert route is not None
        if route.client_protocol in protocols:
            continue
        protocols.add(route.client_protocol)
        lines = route.client_env(base_url=GATEWAY, name=NAME, key=SE_KEY_PLACEHOLDER)
        for variable, value in lines.items():
            assert f"export {variable}={value}" in code
    assert protocols == {
        GatewayProtocol.ANTHROPIC_COMPATIBLE,
        GatewayProtocol.OPENAI_COMPATIBLE,
    }


def test_only_anthropic_keys_show_the_anthropic_lines() -> None:
    """The guide gives an Anthropic key one pair of lines and every other the second."""
    routes = {p: saved_key_route(UUID(int=0), p) for p in saved_key_providers()}
    anthropic = [
        provider.value
        for provider, route in routes.items()
        if route and route.client_protocol is GatewayProtocol.ANTHROPIC_COMPATIBLE
    ]
    assert anthropic == ["anthropic"]
    prose = _prose(_section("settings-api-keys-call-models"))
    assert "Anthropic key" in prose
    assert "every other provider" in prose


def test_the_guide_shows_one_call_per_protocol_with_placeholders_only() -> None:
    """Each curl holds no secret and takes the SE key as its placeholder."""
    section = _section("settings-api-keys-call-models")
    code = _code(section)
    assert f"curl {GATEWAY}/k/{NAME}/v1/messages" in code
    assert f"curl {GATEWAY}/k/{NAME}/v1/chat/completions" in code
    assert code.count(f"Authorization: Bearer {SE_KEY_PLACEHOLDER}") == 2
    assert '"model":' in code
    everything = code + _prose(section)
    assert not re.search(rf"{SE_KEY_PREFIX}[0-9a-f]{{6,}}", everything)
    assert not re.search(r"sk-(ant|proj|or)-", everything)


def test_the_guide_names_no_key_prefix() -> None:
    """A deployment sets its own key prefix, so the guide leaves the default out."""
    section = _section("settings-api-keys-call-models")
    assert SE_KEY_PREFIX not in _prose(section) + _code(section)


def test_the_guide_defines_an_se_key_and_names_every_reasoning_level() -> None:
    """The guide defines an SE key and names every reasoning level the address takes."""
    prose = _prose(_section("settings-api-keys-call-models"))
    assert "An SE key is a key you make on this page" in prose
    for level in URL_REASONING_LEVELS:
        assert re.search(rf"\b{level}\b", prose)


def test_the_guide_lists_each_refusal_the_gateway_gives() -> None:
    """Every refusal the guide quotes is text the gateway source sends."""
    prose = _prose(_section("settings-api-keys-call-models"))
    source = "".join(
        (ROOT / path).read_text()
        for path in (
            "services/gateway-runtime/src/ge_gateway_runtime/main.py",
            "infra/litellm/callbacks/ge_callbacks.py",
        )
    )
    for refusal in REFUSALS:
        assert refusal in prose, refusal
        assert refusal in source, refusal


def test_the_sections_the_pages_link_to_exist() -> None:
    """The guide keeps the slug and heading the Settings pages open it at."""
    blocks = {b["id"]: b for b in _guide()["blocks"]}
    assert blocks["settings-api-keys-call-models"]["type"] == "heading"
    assert "source_refs" in _guide()
    assert "okf/architectures/platform-gateway.md" in _guide()["source_refs"]
