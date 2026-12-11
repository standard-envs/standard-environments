"""The measured rule `agy models` catalog enumeration relies on.

The catalog itself is no longer frozen here (ticket 462: a hand-typed list
went stale the day the account picked up Gemini 3.8 and dropped 3.5). What
stays is the rule the first list's probe established, because it is what
the listing parser (``parse_tab_separated`` in ``ge_core.cli_listing``) still
assumes about every slug `agy models` returns.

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
same kind of reasoning that produced the first, invented Gemini slugs. The
probe agreed, which is the outcome that makes the shortcut tempting and is
not a reason to take it.

So the two Claude slugs accept no effort at all, and every other slug accepts
exactly the one its suffix names -- that asymmetry is the same one Harbor's
adapter already encodes independently in ``_FLASH_ONLY_REASONING_EFFORTS``
(Pro offers high/low while Flash offers high/medium/low): two sources
agreeing rather than one being copied. ``AGY_EFFORT_SUFFIX_PATTERN``
(``ge_cli_core.models.model_shapes``) is that rule, applied to whatever slug the
CLI returns rather than to a list typed here.

**Since 2026-10-02 a base takes the tier through `--effort`.** The measurement above
only probed suffixed slugs. A probe on agy 1.2.14 ran `--model gemini-3.8-flash
--effort high` successfully (plans/probes/2026-10-01-cli-model-lists), the shape
Harbor's adapter passes, so the listing folds each `<base>-<tier>` into one base
whose efforts are the tiers listed. LiteLLM prices the base name and not the
suffixed slug, which is how agy runs lost their cost after the suffixed slugs
shipped. An earlier run's suffixed slug still admits through its base.

**Non-Gemini models are offered on the account owner's explicit decision**
(principal, 2026-08-26: "for antigravity we also have capability to use these
models we should add"). They were withheld until then -- driving a third
party's model through an Antigravity subscription is a licensing posture, and
the standing rule is to refuse rather than guess. The person holding the
subscription decided, and the live catalog now offers whatever `agy models`
lists under that decision, not a frozen subset of it.
"""

from __future__ import annotations

__all__ = ["ANTIGRAVITY_ROUTE_PREFIX"]

#: Harbor's adapter requires a `provider/model` name and then discards the
#: prefix (`model = self.model_name.split("/")[-1]`), so the prefix is free.
#: `antigravity/` is the honest one: Antigravity serves all of these, and not
#: all of them are Google's own models.
ANTIGRAVITY_ROUTE_PREFIX = "antigravity"
