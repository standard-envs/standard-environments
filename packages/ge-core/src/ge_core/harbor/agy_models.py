"""What `agy` will actually run, measured against a real Antigravity account.

Every entry here was read from `agy models` and then probed one slug at a time;
nothing is inferred from a name. The first version of this catalog *was*
inferred -- `gemini-3-pro`, `gemini-3-flash` -- and a live trial died on
``invalid model selection ... not recognized as a known model`` after
authenticating far enough for `agy` to print the real list.

**Effort is a property of the slug, not a separate axis.** `agy` bakes the
reasoning tier into the model id (`gemini-3.1-pro-high`), and `--effort` is
accepted only when omitted or when it repeats what the slug already says.
Measured 2026-08-26 against the principal's account:

    gemini-3.1-pro-high        --effort high    SUCCESS
    gemini-3.1-pro-high        --effort low     ERROR
    gemini-3.1-pro-low         --effort low     SUCCESS
    gpt-oss-120b-medium        --effort medium  SUCCESS
    gpt-oss-120b-medium        --effort high    ERROR
    claude-sonnet-4-6          (no flag)        SUCCESS
    claude-sonnet-4-6          --effort high    ERROR
        'invalid model selection (--model "claude-sonnet-4-6" --effort "high"):
         --effort is not supported for model "claude-sonnet-4-6"'
    claude-opus-4-6-thinking   (no flag)        SUCCESS   (probed 2026-08-26)
    claude-opus-4-6-thinking   --effort high    ERROR     (probed 2026-08-26)
        'invalid model selection (--model "claude-opus-4-6-thinking" --effort
         "high"): --effort is not supported for model
         "claude-opus-4-6-thinking"'

The opus line is its own probe, not an inference from the sonnet one. It was
inferred in the first version of this file, which is precisely the shortcut
this docstring forbids: "both Claude models presumably behave alike" is the
same kind of reasoning that produced `gemini-3-pro`. The probe agreed, which
is the outcome that makes the shortcut tempting and is not a reason to take it.

So the two Claude slugs accept no effort at all, and every other slug accepts
exactly the one its suffix names. That asymmetry is the same one Harbor's
adapter already encodes independently in ``_FLASH_ONLY_REASONING_EFFORTS`` --
Pro offers high/low while Flash offers high/medium/low -- which is two sources
agreeing rather than one being copied.

Harbor's adapter never passes `--effort` unless a `reasoning_effort` is set on
the agent, and the platform does not set one, so every slug below runs as
listed. `EFFORTS` is recorded anyway because the day something does pass an
effort, the accepted value has to come from a measurement rather than a guess.

**The non-Gemini models are offered on the account owner's explicit decision**
(principal, 2026-08-26: "for antigravity we also have capability to use these
models we should add"). They were withheld until then -- driving a third
party's model through an Antigravity subscription is a licensing posture, and
the standing rule is to refuse rather than guess. The person holding the
subscription has now decided, which is the only signal that could settle it.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "AGY_MODELS",
    "ANTIGRAVITY_ROUTE_PREFIX",
    "AgyModel",
    "agy_route_names",
]

#: Harbor's adapter requires a `provider/model` name and then discards the
#: prefix (`model = self.model_name.split("/")[-1]`), so the prefix is free.
#: `antigravity/` is the honest one: Antigravity serves all of these, and not
#: all of them are Google's own models.
ANTIGRAVITY_ROUTE_PREFIX = "antigravity"


@dataclass(frozen=True)
class AgyModel:
    """One slug `agy models` returned, with what it accepts."""

    #: The exact id `agy --model` takes. Never constructed from parts.
    slug: str
    #: The label Antigravity's own switcher shows, kept for the UI.
    display_name: str
    #: Reasoning efforts `--effort` accepts for this slug, measured one call at
    #: a time. Empty means the flag is rejected outright.
    efforts: frozenset[str]

    @property
    def route(self) -> str:
        return f"{ANTIGRAVITY_ROUTE_PREFIX}/{self.slug}"


def _model(slug: str, display_name: str, *efforts: str) -> AgyModel:
    return AgyModel(slug=slug, display_name=display_name, efforts=frozenset(efforts))


#: The full measured enumeration, in the order `agy models` returns it.
#:
#: The order is agy's, kept rather than sorted, and it happens to be a useful
#: one: Flash leads, so a client that defaults to the first entry lands on the
#: cheapest tier rather than the most expensive. Reordering would have to
#: justify losing both properties.
AGY_MODELS: tuple[AgyModel, ...] = (
    _model("gemini-3.7-flash-high", "Gemini 3.7 Flash (High)", "high"),
    _model("gemini-3.7-flash-medium", "Gemini 3.7 Flash (Medium)", "medium"),
    _model("gemini-3.7-flash-low", "Gemini 3.7 Flash (Low)", "low"),
    _model("gemini-3.6-flash-high", "Gemini 3.6 Flash (High)", "high"),
    _model("gemini-3.6-flash-medium", "Gemini 3.6 Flash (Medium)", "medium"),
    _model("gemini-3.6-flash-low", "Gemini 3.6 Flash (Low)", "low"),
    _model("gemini-3.5-flash-high", "Gemini 3.5 Flash (High)", "high"),
    _model("gemini-3.5-flash-medium", "Gemini 3.5 Flash (Medium)", "medium"),
    _model("gemini-3.5-flash-low", "Gemini 3.5 Flash (Low)", "low"),
    _model("gemini-3.1-pro-high", "Gemini 3.1 Pro (High)", "high"),
    _model("gemini-3.1-pro-low", "Gemini 3.1 Pro (Low)", "low"),
    # No effort argument at all -- measured, not assumed.
    _model("claude-sonnet-4-6", "Claude Sonnet 4.6 (Thinking)"),
    _model("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"),
    _model("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)", "medium"),
)


def agy_route_names() -> tuple[str, ...]:
    """Every offered route, as Harbor-shaped `provider/model` names."""
    return tuple(model.route for model in AGY_MODELS)
