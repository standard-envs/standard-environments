"""The gateway's end cache marker, for a call its client marked short of the end."""

from __future__ import annotations

import copy

import pytest
from litellm.integrations.anthropic_cache_control_hook import (
    CACHE_BREAKPOINT_KEYS,
    AnthropicCacheControlHook,
)
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.anthropic.messages.adapters.handler import (
    LiteLLMMessagesToCompletionTransformationHandler,
)
from litellm.llms.anthropic.messages.native.transformation import (
    AnthropicMessagesConfig,
)
from litellm.llms.anthropic.messages.native.utils import (
    AnthropicMessagesRequestUtils,
    prepare_native_messages,
)
from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig
from litellm.llms.openrouter.chat.transformation import OpenrouterConfig
from litellm.llms.vertex_ai.vertex_ai_partner_models.anthropic.transformation import (
    VertexAIAnthropicConfig,
)
from litellm.types.router import GenericLiteLLMParams
from litellm.types.utils import CallTypes
from litellm.utils import get_optional_params
from test_ge_callbacks import _callbacks

MARK = {"type": "ephemeral"}
HOUR = {"type": "ephemeral", "ttl": "1h"}
OPENAI_BASE = "https://api.openai.com/v1"
ANTHROPIC_BASE = "https://api.anthropic.com"
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
CHEAPER_BASE = "https://api.cheaperinference.com/v1"
SYSTEM_AND_END: list[dict] = [
    {"location": "message", "role": "system"},
    {"location": "message", "index": -1},
]


def _text(text: str, *, marked: bool = False) -> dict:
    """One text block, carrying the cache marker when *marked*."""
    return {"type": "text", "text": text, **({"cache_control": MARK} if marked else {})}


def _msg(role: str, *, marked: bool = False) -> dict:
    """One chat message holding a single text block."""
    return {"role": role, "content": [_text("x", marked=marked)]}


def _chat(*messages: dict, points: list[dict] = SYSTEM_AND_END, **fields) -> dict:
    """The kwargs the router hands the deployment hook for a chat call it marks."""
    return {
        "model": "claude-haiku-5-5",
        "messages": list(messages),
        "cache_control_injection_points": copy.deepcopy(points),
        **fields,
    }


def _short_of_its_end() -> dict:
    """A conversation whose client marked only its system prompt."""
    return _chat(
        _msg("system", marked=True), _msg("user"), _msg("assistant"), _msg("user")
    )


def _after_a_tool_call(last: dict) -> dict:
    """A chat call whose system prompt is marked, whose assistant called a tool, and
    whose last message is *last*."""
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "f", "arguments": "{}"},
    }
    return _chat(
        _msg("system", marked=True),
        _msg("user"),
        {"role": "assistant", "content": None, "tool_calls": [call]},
        last,
    )


async def _filled(kwargs: dict, call_type: object = "acompletion") -> dict:
    """What the router's deployment hook returns for *kwargs*."""
    hook = _callbacks().proxy_handler_instance
    return await hook.async_pre_call_deployment_hook(kwargs, call_type)


def _markers_in(node: object) -> int:
    """Cache markers anywhere inside *node*, blocks nested in a tool result included."""
    if isinstance(node, dict):
        own = node.get("cache_control") is not None
        return own + sum(_markers_in(value) for value in node.values())
    if isinstance(node, list):
        return sum(_markers_in(value) for value in node)
    return 0


def _sent_markers(kwargs: dict) -> int:
    """Markers in the Anthropic request LiteLLM's own chat pass and transform build
    from a copy of *kwargs* (the transform edits the list it is given), no network."""
    model, messages = kwargs["model"], copy.deepcopy(kwargs["messages"])
    params = {
        key: copy.deepcopy(value)
        for key, value in kwargs.items()
        if key not in {"model", "messages"}
    }
    AnthropicCacheControlHook.maybe_seed_default_injection_points(
        params, messages, model, "anthropic", kwargs.get("tools")
    )
    _, messages, _ = AnthropicCacheControlHook().get_chat_completion_prompt(
        model, messages, params, None, None, {}
    )
    body = AnthropicConfig().transform_request(
        model, messages, {"max_tokens": 16}, {}, {}
    )
    return _markers_in([body.get("system"), body["messages"]])


def _marker_paths(node: object, path: str = "") -> list[str]:
    """Where a marker (`cache_control`, `prompt_cache_breakpoint` or Bedrock's
    `cachePoint`) sits in *node*."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in (*CACHE_BREAKPOINT_KEYS, "cachePoint") and value is not None:
                found.append(path)
            else:
                found += _marker_paths(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _marker_paths(value, f"{path}[{index}]")
    return found


def _convo(*, system_marked: bool, string_end: bool) -> list[dict]:
    """Four turns whose last holds a string or a block list."""
    end = {"role": "user", "content": "last" if string_end else [_text("last")]}
    return [_msg("system", marked=system_marked), _msg("user"), _msg("assistant"), end]


def _on_the_wire(config, kwargs: dict) -> list[str]:
    """Marker paths LiteLLM's chat pass and *config* build from *kwargs*."""
    params = copy.deepcopy(kwargs)
    model = params.pop("model")
    messages = params.pop("messages")
    deployment = {
        key: params[key] for key in ("custom_llm_provider", "api_base") if key in params
    }
    AnthropicCacheControlHook.maybe_seed_default_injection_points(
        params,
        messages,
        model,
        deployment.get("custom_llm_provider"),
        api_base=deployment.get("api_base"),
    )
    _, messages, params = AnthropicCacheControlHook().get_chat_completion_prompt(
        model, messages, params, None, None, {}
    )
    optional = {
        "max_tokens": 16,
        **{key: value for key, value in params.items() if key not in deployment},
    }
    if deployment.get("custom_llm_provider") == "openrouter":
        optional = get_optional_params(
            model=model,
            messages=messages,
            custom_llm_provider="openrouter",
            drop_params=True,
            **optional,
        )
    body = config().transform_request(model, messages, optional, deployment, {})
    return _marker_paths(body)


@pytest.mark.parametrize("string_end", [False, True], ids=["block end", "string end"])
@pytest.mark.parametrize(
    ("route", "config", "keeps"),
    [
        pytest.param(
            {"model": "claude-haiku-5-5", "api_base": ANTHROPIC_BASE},
            AnthropicConfig,
            True,
            id="Anthropic",
        ),
        pytest.param(
            {"model": "claude-haiku-5-5"},
            VertexAIAnthropicConfig,
            True,
            id="Vertex AI",
        ),
        pytest.param(
            {"model": "anthropic.claude-haiku-5-5-v1:0"},
            AmazonConverseConfig,
            True,
            id="Bedrock Converse",
        ),
        pytest.param(
            {
                "model": "anthropic/claude-haiku-5-5",
                "api_base": OPENROUTER_BASE,
                "custom_llm_provider": "openrouter",
            },
            OpenrouterConfig,
            True,
            id="OpenRouter Claude",
        ),
        pytest.param(
            {
                "model": "openai/gpt-6.2-sol",
                "api_base": OPENROUTER_BASE,
                "custom_llm_provider": "openrouter",
            },
            OpenrouterConfig,
            False,
            id="OpenRouter OpenAI model with a write price",
        ),
        pytest.param(
            {
                "model": "deepseek/deepseek-chat",
                "api_base": OPENROUTER_BASE,
                "custom_llm_provider": "openrouter",
            },
            OpenrouterConfig,
            False,
            id="OpenRouter DeepSeek",
        ),
    ],
)
async def test_the_fill_puts_what_litellm_itself_puts_on_each_providers_wire(
    route: dict, config, keeps: bool, string_end: bool
) -> None:
    """A filled call goes out as the same conversation unmarked does, on each pinned
    transform; OpenRouter drops an OpenAI model's markers, so both are empty there."""
    kwargs = _chat(*_convo(system_marked=True, string_end=string_end), **route)
    wanted = _on_the_wire(
        config, _chat(*_convo(system_marked=False, string_end=string_end), **route)
    )

    sent = await _filled(kwargs)

    assert bool(wanted) is keeps
    assert _on_the_wire(config, sent) == wanted


async def test_a_client_marked_first_turn_keeps_only_its_system_marker() -> None:
    """A first turn with a client marker keeps the deployment's points inactive."""
    kwargs = _chat(_msg("system", marked=True), _msg("user"))

    sent = await _filled(kwargs)

    assert _sent_markers(sent) == 1


async def test_a_call_marked_short_of_its_end_gets_the_end_marker() -> None:
    """The hook supplies the end marker after disabling configured injection."""
    kwargs = _short_of_its_end()
    # LiteLLM 1.109.0 applies the configured end point beside the client's marker.
    assert _sent_markers(kwargs) == 2

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK
    assert _sent_markers(sent) == 2


async def test_a_deeply_nested_tool_result_still_gets_the_end_marker() -> None:
    """The marker count walks nested content without recursion, so a tool result nested
    past Python's recursion limit does not turn the fill into a 500."""
    nested: dict = _text("o")
    for _ in range(5000):
        nested = {"type": "tool_result", "tool_use_id": "t1", "content": [nested]}
    kwargs = _short_of_its_end()
    kwargs["messages"][1] = {"role": "user", "content": [nested]}

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


def _tool_with_a_property(name: str, *, chat: bool) -> dict:
    """A tool whose input schema has a property called *name*, in the chat shape or
    Anthropic's."""
    schema = {"type": "object", "properties": {name: {"type": "string"}}}
    if chat:
        return {"type": "function", "function": {"name": "f", "parameters": schema}}
    return {"name": "f", "input_schema": schema}


MARKER_NAMED_PROPERTIES = [
    pytest.param(
        _tool_with_a_property("cache_control", chat=True), id="a chat tool's parameter"
    ),
    pytest.param(
        _tool_with_a_property("prompt_cache_breakpoint", chat=False),
        id="an Anthropic tool's schema property",
    ),
]


@pytest.mark.parametrize("tool", MARKER_NAMED_PROPERTIES)
async def test_a_schema_property_named_like_a_marker_does_not_make_a_client_marker(
    tool: dict,
) -> None:
    """Only a marker on the tool itself counts, so a request marking nothing is left to
    LiteLLM, whose system marker the fill would otherwise make it drop."""
    kwargs = _chat(
        _msg("system"), _msg("user"), _msg("assistant"), _msg("user"), tools=[tool]
    )
    before = copy.deepcopy(kwargs)

    assert await _filled(kwargs) == before


@pytest.mark.parametrize("tool", MARKER_NAMED_PROPERTIES)
async def test_a_schema_property_named_like_a_marker_takes_none_of_the_four(
    tool: dict,
) -> None:
    """Three client markers and such a property still leave room for the end marker."""
    kwargs = _chat(
        _msg("system", marked=True),
        _msg("user", marked=True),
        _msg("assistant", marked=True),
        _msg("user"),
        tools=[tool],
    )

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


async def test_a_tool_use_input_named_like_a_marker_is_no_client_marker() -> None:
    """A `tool_use` input is the tool's arguments, so a key in it is no marker."""
    use = {"type": "tool_use", "id": "t1", "name": "f", "input": {"cache_control": "x"}}
    kwargs = _chat(
        _msg("system"),
        _msg("user"),
        {"role": "assistant", "content": [use]},
        _msg("user"),
    )
    before = copy.deepcopy(kwargs)

    assert await _filled(kwargs, "anthropic_messages") == before


@pytest.mark.parametrize("call_type", ["acompletion", CallTypes.acompletion])
async def test_the_call_type_may_be_a_string_or_litellms_enum(call_type) -> None:
    """LiteLLM's wrapper hands the hook a `CallTypes` member, which is a `str` Enum."""
    sent = await _filled(_short_of_its_end(), call_type)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


async def test_the_end_marker_goes_on_a_messages_calls_last_tool_result() -> None:
    """On /v1/messages the system prompt is a top level field, and LiteLLM's own pass
    stands down once the end carries a marker."""
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "done"}
    kwargs = {
        "model": "claude-haiku-5-5",
        "system": [_text("rules", marked=True)],
        "messages": [
            {"role": "user", "content": [_text("go")]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1"}]},
            {"role": "user", "content": [result]},
        ],
        "cache_control_injection_points": copy.deepcopy(SYSTEM_AND_END),
    }

    sent = await _filled(kwargs, "anthropic_messages")

    assert sent["messages"][-1]["content"][-1] == {**result, "cache_control": MARK}
    options = dict(sent)
    messages, system = AnthropicCacheControlHook.maybe_inject_cache_control(
        sent["messages"], sent["system"], options, "claude-haiku-5-5", "anthropic"
    )
    assert (
        AnthropicCacheControlHook.count_request_cache_breakpoints(messages, system) == 2
    )
    assert "cache_control_injection_points" not in options


@pytest.mark.parametrize(
    ("kwargs", "keeps_injection_points"),
    [
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {"role": "user", "content": [{**_text("x"), "cache_control": HOUR}]},
            ),
            False,
            id="the end block is already marked, as the client chose",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {"role": "user", "content": "x", "cache_control": HOUR},
            ),
            False,
            id="the end message is marked itself",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user", marked=True),
                _msg("assistant", marked=True),
                _msg("user"),
                tools=[{"name": "f", "cache_control": MARK}],
            ),
            False,
            id="four markers, a tool among them",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user", marked=True),
                _msg("assistant", marked=True),
                _msg("user"),
                tools=[{"type": "function", "function": {"cache_control": MARK}}],
            ),
            False,
            id="four markers, a tool marked under function",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user", marked=True),
                _msg("assistant", marked=True),
                _msg("user"),
                tools=[{"name": "f", "prompt_cache_breakpoint": {"mode": "explicit"}}],
            ),
            False,
            id="four markers, a tool holding a prompt_cache_breakpoint",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [{**_text("o"), "cache_control": HOUR}],
                        }
                    ],
                },
            ),
            False,
            id="the end block holds a marker nested in its own content",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                {
                    "role": "user",
                    "content": [{**_text("a"), "cache_control": HOUR}, _text("b")],
                },
            ),
            False,
            id="the end message's first block holds a 1h marker, its last none",
        ),
        pytest.param(
            _chat(_msg("system"), _msg("user"), _msg("assistant"), _msg("user")),
            True,
            id="the client marked nothing",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                _msg("user"),
                points=[{"location": "message", "role": "system"}],
            ),
            False,
            id="the deployment marks the system prompt only",
        ),
        pytest.param(
            _chat(
                _msg("system", marked=True),
                _msg("user"),
                _msg("assistant"),
                _msg("user"),
                points=[],
            ),
            True,
            id="the deployment names no points",
        ),
        pytest.param(
            _chat(_msg("system", marked=True), _msg("user")),
            False,
            id="a one-shot request holds no assistant turn",
        ),
        pytest.param(
            _chat(_msg("system", marked=True), _msg("user"), _msg("assistant")),
            False,
            id="the only assistant turn is the end, a prefill",
        ),
        pytest.param(
            _short_of_its_end() | {"model": "openai/gpt-6", "api_base": OPENAI_BASE},
            False,
            id="OpenAI's own API with a model that takes its breakpoint",
        ),
        pytest.param(
            _short_of_its_end()
            | {
                "model": "openai/gpt-6",
                "api_base": CHEAPER_BASE,
                "prompt_cache_options": {"mode": "explicit"},
            },
            False,
            id="the call opts in to OpenAI's explicit prompt cache on another host",
        ),
    ],
)
async def test_a_call_the_rule_does_not_reach_goes_as_the_client_sent_it(
    kwargs: dict,
    keeps_injection_points: bool,
) -> None:
    """The fill needs one to three client markers, an unmarked end, an assistant turn,
    the deployment's own last-message point and a `cache_control` provider."""
    expected = copy.deepcopy(kwargs)
    if not keeps_injection_points:
        del expected["cache_control_injection_points"]

    sent = await _filled(kwargs)

    assert sent == expected


@pytest.mark.parametrize(
    "fields",
    [
        {"model": "openai/gpt-6", "api_base": CHEAPER_BASE},
        {"model": "openai/claude-haiku-5-5", "api_base": CHEAPER_BASE},
        {"model": "openai/qwen3.5-flash", "api_base": CHEAPER_BASE},
        {
            "model": "openai/gpt-6",
            "api_base": OPENAI_BASE,
            "custom_llm_provider": "azure",
        },
    ],
    ids=["gpt-6 elsewhere", "a Claude model", "a Qwen model", "another provider"],
)
async def test_a_call_in_the_cache_control_dialect_still_gets_the_end_marker(
    fields: dict,
) -> None:
    """LiteLLM writes `prompt_cache_breakpoint` only for OpenAI's own API, so the host
    and the provider decide as well as the model."""
    kwargs = _short_of_its_end() | fields

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


def _marked_message(role: str) -> dict:
    """A message whose marker block is its own object, not one shared with another."""
    return {"role": role, "content": [_text("x", marked=True)]}


async def test_a_marker_on_a_tool_call_counts_toward_the_four() -> None:
    """A marker on an assistant tool call reaches the provider as its own breakpoint,
    so three marked messages plus one leave no slot and the end stays unmarked."""
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "f", "arguments": "{}"},
        "cache_control": MARK,
    }
    kwargs = _chat(
        _marked_message("system"),
        _marked_message("user"),
        _marked_message("user"),
        {"role": "assistant", "content": None, "tool_calls": [call]},
        _msg("user"),
    )
    expected = copy.deepcopy(kwargs)
    del expected["cache_control_injection_points"]

    assert await _filled(kwargs) == expected


async def test_a_marker_under_a_tool_calls_function_is_counted_once() -> None:
    """The marker sits on the tool call's function, so counting the entry and then the
    function spends two slots; three marked messages plus it still get the end."""
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "f", "arguments": "{}", "cache_control": MARK},
    }
    kwargs = _chat(
        _marked_message("system"),
        _marked_message("user"),
        {"role": "assistant", "content": None, "tool_calls": [call]},
        _msg("user"),
    )

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


async def test_a_marker_inside_a_tool_result_counts_toward_the_four() -> None:
    """Anthropic counts a marker nested in a tool result's content; so does the fill."""
    nested = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": [_text("o", marked=True)],
    }
    kwargs = _chat(
        _msg("user", marked=True),
        _msg("assistant", marked=True),
        {"role": "user", "content": [nested]},
        _msg("assistant"),
        _msg("user"),
        system=[_text("rules", marked=True)],
    )
    before = copy.deepcopy(kwargs)

    sent = await _filled(kwargs, "anthropic_messages")

    assert sent == {
        key: value
        for key, value in before.items()
        if key != "cache_control_injection_points"
    }


REQUEST_CACHE_FIELDS = [
    pytest.param({"cache_control": MARK}, id="request field"),
    pytest.param({"extra_body": {"cache_control": MARK}}, id="extra body"),
]
OPENROUTER_CLAUDE = {
    "model": "anthropic/claude-haiku-5-5",
    "custom_llm_provider": "openrouter",
    "api_base": OPENROUTER_BASE,
}
CHAT_CACHE_PATHS = [
    "",
    ".messages[0].content[0]",
    ".messages[1].content[0]",
    ".messages[2].content[0]",
]


@pytest.mark.parametrize("fields", REQUEST_CACHE_FIELDS)
async def test_request_level_cache_control_uses_the_fourth_chat_slot(
    fields: dict,
) -> None:
    """OpenRouter receives three marked messages and the request-level marker."""
    kwargs = _chat(
        _msg("system", marked=True),
        _msg("user", marked=True),
        _msg("assistant", marked=True),
        _msg("user"),
        **OPENROUTER_CLAUDE,
        **fields,
    )
    expected = copy.deepcopy(kwargs)
    del expected["cache_control_injection_points"]

    sent = await _filled(kwargs)

    assert sent == expected
    assert sorted(_on_the_wire(OpenrouterConfig, sent)) == CHAT_CACHE_PATHS


@pytest.mark.parametrize("fields", REQUEST_CACHE_FIELDS)
async def test_request_level_cache_control_reserves_a_messages_slot(
    fields: dict,
) -> None:
    """Native Messages drops the envelope while its chat bridge sends the marker."""
    kwargs = _chat(
        _msg("user", marked=True),
        _msg("assistant", marked=True),
        _msg("user"),
        system=[_text("rules", marked=True)],
        **fields,
    )
    expected = copy.deepcopy(kwargs)
    del expected["cache_control_injection_points"]

    sent = await _filled(kwargs, "anthropic_messages")

    assert sent == expected
    options = copy.deepcopy(sent)
    model = options.pop("model")
    messages = options.pop("messages")
    system = options.pop("system")
    messages, system = prepare_native_messages(
        messages, system, options, model=model, custom_llm_provider="anthropic"
    )
    native_options = (
        AnthropicMessagesRequestUtils.get_requested_anthropic_messages_optional_param(
            {**options, "system": system, "max_tokens": 16},
            model=model,
            custom_llm_provider="anthropic",
        )
    )
    native = AnthropicMessagesConfig().transform_anthropic_messages_request(
        model, messages, native_options, GenericLiteLLMParams(), {}
    )
    native_paths = [".messages[0].content[0]", ".messages[1].content[0]", ".system[0]"]
    if "cache_control" in fields:
        native_paths.insert(0, "")
    assert "extra_body" not in native
    assert sorted(_marker_paths(native)) == native_paths

    bridge, _ = (
        LiteLLMMessagesToCompletionTransformationHandler._prepare_completion_kwargs(
            max_tokens=16,
            messages=messages,
            system=system,
            model=OPENROUTER_CLAUDE["model"],
            extra_kwargs={
                **options,
                "custom_llm_provider": "openrouter",
                "api_base": OPENROUTER_BASE,
            },
        )
    )
    assert sorted(_on_the_wire(OpenrouterConfig, bridge)) == CHAT_CACHE_PATHS


async def test_a_call_with_no_client_marker_is_left_to_litellms_own_markers() -> None:
    """LiteLLM adds its system and end markers itself when the client sent none."""
    kwargs = _chat(_msg("system"), _msg("user"), _msg("assistant"), _msg("user"))

    sent = await _filled(kwargs)

    assert _sent_markers(sent) == 2


@pytest.mark.parametrize("call_type", ["aresponses", "aembedding"])
async def test_a_call_type_the_fill_does_not_cover_is_left_alone(call_type) -> None:
    """LiteLLM 1.100.4 marks the last Responses item whatever the client marked (probe
    2026-11-20), so the fill adds nothing there."""
    kwargs = _short_of_its_end()
    before = copy.deepcopy(kwargs)

    assert await _filled(kwargs, call_type) == before


async def test_a_responses_input_is_left_as_the_client_sent_it() -> None:
    """A Responses call carries `input`, and nothing in it is marked by the hook."""
    item = {"type": "message", "role": "user", "content": [_text("b")]}
    kwargs = {
        "model": "claude-haiku-5-5",
        "input": [{**item, "content": [_text("a", marked=True)]}, item],
        "cache_control_injection_points": copy.deepcopy(SYSTEM_AND_END),
    }
    before = copy.deepcopy(kwargs)

    assert await _filled(kwargs, "aresponses") == before


@pytest.mark.parametrize(
    "tool",
    [
        {"name": "f", "cache_control": MARK},
        {"type": "function", "function": {"name": "f", "cache_control": MARK}},
    ],
)
async def test_a_marked_tool_is_the_clients_only_marker(tool: dict) -> None:
    """LiteLLM stands down for a marked tool, so a request marking only a tool gets
    the end marker too."""
    kwargs = _chat(
        _msg("system"), _msg("user"), _msg("assistant"), _msg("user"), tools=[tool]
    )

    sent = await _filled(kwargs)

    assert sent["messages"][-1]["content"][-1]["cache_control"] == MARK


@pytest.mark.parametrize(
    "last",
    [
        {"role": "user", "content": "second"},
        {"role": "tool", "tool_call_id": "c1", "content": "second"},
    ],
    ids=["user", "tool"],
)
async def test_an_end_holding_a_string_becomes_one_marked_text_part(last: dict) -> None:
    """A string has nowhere to carry the marker, so it becomes one text block that does,
    and Anthropic receives it."""
    sent = await _filled(_after_a_tool_call(last))

    assert sent["messages"][-1]["content"] == [_text("second", marked=True)]
    assert _sent_markers(sent) == 2


@pytest.mark.parametrize("role", ["user", "tool"])
@pytest.mark.parametrize("blank", ["", " \n"], ids=["empty", "whitespace"])
async def test_a_blank_string_end_is_left_as_the_client_sent_it(
    role: str, blank: str
) -> None:
    """A text part must hold text, and LiteLLM sends a tool result's blank string as it
    is, so the fill builds no part from one."""
    last = {"role": role, "content": blank}
    kwargs = _after_a_tool_call(
        last | ({"tool_call_id": "c1"} if role == "tool" else {})
    )
    before = copy.deepcopy(kwargs)

    before.pop("cache_control_injection_points")
    assert await _filled(kwargs) == before


async def test_the_clients_request_is_not_edited_in_place() -> None:
    """The call record reads the client's body, so the hook builds new messages."""
    kwargs = _short_of_its_end()
    before = copy.deepcopy(kwargs)
    messages = kwargs["messages"]

    sent = await _filled(kwargs)

    assert sent["messages"] is not messages
    assert kwargs == before
    assert messages == before["messages"]
