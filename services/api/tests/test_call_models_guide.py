"""The API keys guide says how to call models, as the gateway code does it."""

from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import UUID

import httpx

from ge_api.routers.settings import SE_KEY_PLACEHOLDER
from ge_api.services.docs_seed import load_seed_guides
from ge_core.adapters.openrouter_taxonomy import OpenRouterJevTaxonomyClassifier
from ge_core.credentials.live_probe import ANTHROPIC_VERSION
from ge_core.models.saved_key_routes import (
    SE_KEY_PREFIX,
    URL_REASONING_LEVELS,
    saved_key_providers,
    saved_key_route,
)
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.task_taxonomy import TaxonomyEvidence

# The seed's examples use the production gateway; each installation's Credentials lines
# show its own address, and the guide says so (see the curl intro test below).
GATEWAY = "https://gateway.standardenvs.com"
NAME = "<saved key name>"
ROOT = Path(__file__).resolve().parents[3]
#: The block that holds each protocol's lines, and the one that holds its curl.
LINES = {
    GatewayProtocol.ANTHROPIC_COMPATIBLE: "settings-api-keys-call-models-code",
    GatewayProtocol.OPENAI_COMPATIBLE: "settings-api-keys-call-models-openai-code",
}
CURLS = {
    GatewayProtocol.ANTHROPIC_COMPATIBLE: (
        "settings-api-keys-call-models-curl-anthropic",
        "/v1/messages",
    ),
    GatewayProtocol.OPENAI_COMPATIBLE: (
        "settings-api-keys-call-models-curl-openai",
        "/v1/chat/completions",
    ),
}
#: The headers and body fields a protocol's request needs besides the bearer token.
REQUEST_PARTS = {
    GatewayProtocol.ANTHROPIC_COMPATIBLE: (
        {"anthropic-version": ANTHROPIC_VERSION},
        {"model", "max_tokens", "messages"},
    ),
    GatewayProtocol.OPENAI_COMPATIBLE: ({}, {"model", "messages"}),
}
#: What the front door and the LiteLLM hook answer, with the status they send it with.
REFUSALS = (
    (401, "An SE key is required"),
    (403, "an SE key call must name a saved key"),
    (403, "no saved API key is named"),
    (403, "is revoked"),
    (400, "name a model in the request or the address"),
    (503, "is unreachable; try again"),
    (404, "Not found"),
)
#: What LiteLLM itself answers before the hook runs, for an SE key minted blocked.
LITELLM_REFUSALS = ((401, "Key is blocked"),)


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


def _block(block_id: str) -> dict:
    """The guide block with this id."""
    return next(b for b in _guide()["blocks"] if b["id"] == block_id)


def test_the_guide_shows_the_lines_each_protocol_gets() -> None:
    """Each protocol's block holds the lines Credentials shows its keys, and no more."""
    shown: dict[GatewayProtocol, dict[str, str]] = {}
    for provider in saved_key_providers():
        route = saved_key_route(UUID(int=0), provider)
        assert route is not None
        shown.setdefault(
            route.client_protocol,
            route.client_env(base_url=GATEWAY, name=NAME, key=SE_KEY_PLACEHOLDER),
        )
    assert set(shown) == set(LINES) == set(CURLS)
    for protocol, lines in shown.items():
        code = _code([_block(LINES[protocol])])
        exports = [line for line in code.splitlines() if line.startswith("export ")]
        assert sorted(exports) == sorted(f"export {k}={v}" for k, v in lines.items())


def test_each_protocol_paragraph_leads_into_its_own_lines() -> None:
    """Each protocol's paragraph sits directly before its own lines."""
    routes = {p: saved_key_route(UUID(int=0), p) for p in saved_key_providers()}
    anthropic = [
        provider.value
        for provider, route in routes.items()
        if route and route.client_protocol is GatewayProtocol.ANTHROPIC_COMPATIBLE
    ]
    assert anthropic == ["anthropic"]
    ids = [b["id"] for b in _section("settings-api-keys-call-models")]
    for paragraph, protocol, label in (
        (
            "settings-api-keys-call-models-anthropic",
            GatewayProtocol.ANTHROPIC_COMPATIBLE,
            "Anthropic key",
        ),
        (
            "settings-api-keys-call-models-openai",
            GatewayProtocol.OPENAI_COMPATIBLE,
            "every other provider",
        ),
    ):
        assert ids[ids.index(paragraph) + 1] == LINES[protocol]
        assert label in _prose([_block(paragraph)])


def test_the_guide_shows_one_call_per_protocol_with_placeholders_only() -> None:
    """Each protocol's curl has its own route, no secret and the SE key placeholder."""
    for block_id, route in CURLS.values():
        code = _code([_block(block_id)])
        assert code.startswith(f"curl {GATEWAY}/k/{NAME}{route} ")
        assert code.count(f"Authorization: Bearer {SE_KEY_PLACEHOLDER}") == 1
        assert '"model":' in code
    section = _section("settings-api-keys-call-models")
    everything = _code(section) + _prose(section)
    assert not re.search(rf"{SE_KEY_PREFIX}[0-9a-f]{{6,}}", everything)
    assert not re.search(r"sk-(ant|proj|or)-", everything)


def test_each_curl_carries_the_headers_and_body_its_protocol_needs() -> None:
    """A curl that drops its protocol's header or body field fails the guide test."""
    assert set(REQUEST_PARTS) == set(CURLS)
    for protocol, (headers, fields) in REQUEST_PARTS.items():
        code = _code([_block(CURLS[protocol][0])])
        sent = dict(h.split(": ", 1) for h in re.findall(r'-H "([^"]+)"', code))
        assert {"content-type": "application/json", **headers}.items() <= sent.items()
        body = re.search(r"-d '(.*)'", code, re.S)
        assert body, protocol
        assert fields <= json.loads(body.group(1)).keys()


async def test_the_decisions_curl_is_the_call_our_own_classifier_makes() -> None:
    """The guide's decisions example keeps the classifier's route and body fields."""
    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Keep the classifier's call; its answer does not matter here."""
        sent.append(request)
        return httpx.Response(400)

    named = f"{GATEWAY}/k/saved"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        await OpenRouterJevTaxonomyClassifier(
            http, api_key="k", gateway_url=named
        ).classify(TaxonomyEvidence(task_id="t", benchmark_id="b"))
    route = str(sent[0].url).removeprefix(named)
    ours = json.loads(sent[0].content)

    code = _code([_block("settings-api-keys-call-models-curl-decisions")])
    assert code.startswith(f"curl {GATEWAY}/k/{NAME}{route} ")
    assert code.count(f"Authorization: Bearer {SE_KEY_PLACEHOLDER}") == 1
    body = re.search(r"-d '(.*)'", code, re.S)
    assert body
    shown = json.loads(body.group(1))
    assert shown.keys() == ours.keys()
    questions = {q["type"]: q for q in ours["questions"].values()}
    for question in shown["questions"].values():
        assert question.keys() == questions[question["type"]].keys()


def test_the_guide_says_where_another_installations_address_comes_from() -> None:
    """The examples name one gateway, so the note sits before the first of them."""
    note = _prose([_block("settings-api-keys-call-models-host")])
    assert GATEWAY in note
    assert "Credentials lines" in note
    ids = [b["id"] for b in _section("settings-api-keys-call-models")]
    assert ids.index("settings-api-keys-call-models-host") < min(
        ids.index(block) for block in LINES.values()
    )


def test_the_openrouter_model_rule_is_said_once_before_the_curl_examples() -> None:
    """A reader copying a curl has already read that an OpenRouter id has a vendor."""
    blocks = _section("settings-api-keys-call-models")
    ids = [b["id"] for b in blocks]
    said = [b["id"] for b in blocks if "starts with the vendor" in _prose([b])]
    assert len(said) == 1
    assert ids.index(said[0]) < min(ids.index(block) for block, _ in CURLS.values())


def test_the_guide_names_every_case_where_a_key_shows_no_lines() -> None:
    """The no-lines paragraph also names an installation whose gateway is off."""
    none = _prose([_block("settings-api-keys-call-models-none")])
    for case in (
        "no gateway route",
        "revoked",
        "expired",
        "installation has no gateway",
    ):
        assert case in none
    assert "command line" in none
    assert "invalid explicit port" in none
    assert "Settings omits the gateway setup lines" in none
    assert "site operator to correct the gateway address" in none


def test_the_guide_keeps_calls_only_while_recording_is_on() -> None:
    """The retention claim names the recording switch the Call records section has."""
    claim = _prose([_block("settings-api-keys-call-models-p")])
    assert "while recording is on" in claim
    assert "Stop recording" in _prose([_block("settings-api-keys-call-records-switch")])


def test_the_call_records_guide_describes_the_deletion_action() -> None:
    """The guide explains confirmation, live status and the configured retention."""
    days = json.loads(
        (ROOT / "services/worker/src/ge_worker/call_record_retention.json").read_text()
    )["days"]
    deletion = _prose([_block("settings-api-keys-call-records-deletion")])
    note = _prose([_block("settings-api-keys-call-records-note")])
    for phrase in (
        "Delete saved call records",
        "confirm",
        "pending",
        "without reloading",
        "error",
        "seven days",
        f"{days} days",
    ):
        assert phrase in deletion
    assert f"{days} days" in note
    assert "No automatic retention period" not in deletion
    assert "no configured retention period" not in note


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


def _sent_with(source: str, status: int, text: str) -> bool:
    """Whether the gateway source sends this text with this status in one statement."""
    quoted = re.escape(text)
    pattern = (
        rf'{status},\s*f?"[^"\n]*{quoted}|{quoted}[^)]{{0,40}}status_code={status}'
    )
    return bool(re.search(pattern, source))


def test_the_guide_lists_each_refusal_the_gateway_gives() -> None:
    """Each refusal sits in a guide row with the status the gateway sends it with."""
    table = _block("settings-api-keys-call-models-refused-table")
    rows = [
        ["".join(_texts(cell["content"])) for cell in row["cells"]]
        for row in table["content"]["rows"]
    ]
    source = "".join(
        (ROOT / path).read_text()
        for path in (
            "services/gateway-runtime/src/ge_gateway_runtime/main.py",
            "infra/litellm/callbacks/ge_callbacks.py",
        )
    )
    for status, text in REFUSALS + LITELLM_REFUSALS:
        assert any(r[0] == str(status) and text in r[1] for r in rows), (status, text)
    for status, text in REFUSALS:
        assert _sent_with(source, status, text), (status, text)


def test_the_sections_the_pages_link_to_exist() -> None:
    """The guide keeps the slug and heading the Settings pages open it at."""
    blocks = {b["id"]: b for b in _guide()["blocks"]}
    assert blocks["settings-api-keys-call-models"]["type"] == "heading"
    assert "source_refs" in _guide()
    assert "okf/architectures/platform-gateway.md" in _guide()["source_refs"]
