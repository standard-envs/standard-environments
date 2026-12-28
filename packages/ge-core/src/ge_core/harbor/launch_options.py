"""Launch options read from pinned Harbor agents' ``options_model`` (or legacy
``CLI_FLAGS``/``ENV_VARS``), filtered by one policy, admitted as agent kwargs."""

from __future__ import annotations

import inspect
import re
import types
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from typing import Any, Literal, Union, cast, get_args, get_origin

from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_core.harbor.custom_agent_loader import (
    custom_agent_binding,
    load_custom_agent_class,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.pinned_clis import pinned_cli
from ge_core.ports.model_gateway import CatalogModel

__all__ = [
    "CATALOG_CONTEXT_WINDOWS",
    "CATALOG_EFFORTS",
    "EFFORT_OPTION",
    "GATEWAY_OPTION_PROVIDERS",
    "LAUNCH_OPTION_POLICY",
    "spelled_scalar",
    "LaunchOption",
    "LaunchOptionKind",
    "LaunchOptionPolicy",
    "LaunchOptionRefused",
    "Scalar",
    "admit_launch_options",
    "catalog_choices_for",
    "declared_launch_options",
    "effort_option",
    "launch_options_for",
    "plugin_launch_options",
    "provider_row_for_harness",
    "takes_a_tier",
    "user_facing_launch_options",
]

LaunchOptionKind = Literal["str", "int", "bool", "enum"]
Scalar = str | int | bool

#: Catalog fields a bound launch option's choices may come from.
CATALOG_EFFORTS = "efforts"
CATALOG_CONTEXT_WINDOWS = "context_windows"
#: The launch option that names a run's reasoning level.
EFFORT_OPTION = "reasoning_effort"
#: Gateway providers accepting each harness-declared launch option: every registry row,
#: since every route carries the level upstream (wire check 2026-12-19).
GATEWAY_OPTION_PROVIDERS = {
    EFFORT_OPTION: tuple(
        dict.fromkeys(str(row.credential_provider) for row in MODEL_PROVIDERS.values())
    )
}
#: Free strings an agent hands to the model untouched (mini-swe-agent, swe-agent):
#: with no provider row binding them, their values are the model's catalog field.
PASSTHROUGH_CATALOG_BINDINGS = {EFFORT_OPTION: CATALOG_EFFORTS}
#: Row-less agents reviewed as handing that free string to the model untouched; others
#: (cline-cli's `thinking`, antigravity-sdk's Gemini levels) map it into their own.
PASSTHROUGH_EFFORT_HARNESSES = frozenset(
    {"aider", "computer-1", "mini-swe-agent", "openhands", "openhands-sdk", "swe-agent"}
)
_INT_SPELLING = re.compile(r"-?[0-9]+")


class LaunchOptionRefused(ValueError):
    """A launch option or value the pinned agent, the policy, or the catalog rejects."""


@dataclass(frozen=True, slots=True)
class LaunchOption:
    """One agent tunable as Harbor declares it, kind-normalised for callers."""

    name: str
    kind: LaunchOptionKind
    choices: tuple[str, ...] = ()
    default: Scalar | None = None
    #: `agent_option`: an `options_model` field the adapter reads itself.
    source: Literal["cli_flag", "env_var", "agent_option"] = "cli_flag"
    #: Set when the provider row binds the option to a catalog field.
    catalog_field: str | None = None
    #: A model listing tiers runs only at a level the launch names; no CLI default.
    required: bool = False

    @property
    def gateway_providers(self) -> tuple[str, ...]:
        """Providers accepting this bounded option through the harness's own flag."""
        return (
            GATEWAY_OPTION_PROVIDERS.get(self.name, ())
            if self.kind == "enum" and (self.choices or self.catalog_field)
            else ()
        )


@dataclass(frozen=True, slots=True)
class LaunchOptionPolicy:
    """What is user-facing: kinds allowed by default, names denied until reviewed,
    and free-string names explicitly allowed (a catalog binding also allows one)."""

    allowed_kinds: frozenset[str] = frozenset({"enum", "bool", "int"})
    denied_names: frozenset[str] = frozenset()
    #: Name prefixes denied as a family, so a later pin's new member stays hidden.
    denied_prefixes: tuple[str, ...] = ()
    allowed_str_names: frozenset[str] = frozenset()
    #: Safe range for every int option (turns, tokens, milliseconds); PR 387 r5.
    int_range: tuple[int, int] = (0, 10_000_000)

    def admits(self, option: LaunchOption) -> bool:
        if option.name in self.denied_names or option.name.startswith(
            self.denied_prefixes
        ):
            return False
        if option.catalog_field is not None:
            return True
        if option.kind == "str":
            return option.name in self.allowed_str_names
        return option.kind in self.allowed_kinds


#: Denied by name until reviewed: command, path, package, install, tool and permission
#: flags, cost limits (the meter rule), and codex continue_* (awaits a 20 h trial).
LAUNCH_OPTION_POLICY = LaunchOptionPolicy(
    denied_names=frozenset(
        {
            "allowed_tools",
            "config_file",
            "cost_limit",
            "disallowed_tools",
            "enable_github_mcp_server",
            "guidelines_filename",
            "max_budget_usd",
            # Harbor refuses it without `continue_prompt`, which `continue_` hides.
            "max_continues",
            "max_price",
            "nat_repo",
            "openclaw_agent_id",
            "per_instance_cost_limit",
            "permission_mode",
            "sandbox",
            "skip_install",
            "test_cmd",
            "total_cost_limit",
            "workflow_package",
        }
    ),
    # `dangerously_*` disables an agent safeguard (codex hook trust in 0.24).
    denied_prefixes=("continue_", "dangerously_"),
)


def provider_row_for_harness(harness: str) -> ModelProvider | None:
    """The provider row that names this harness, if any (codex, claude-code, ...)."""
    return next(
        (row for row in MODEL_PROVIDERS.values() if row.harness == harness), None
    )


def _agent_class(harness: str) -> type[Any]:
    """Load the direct or factory Harbor agent class for *harness*."""
    binding = custom_agent_binding(harness)
    if binding is not None:
        return load_custom_agent_class(binding)
    with local_litellm_model_cost_map():
        from harbor.agents.factory import AgentFactory

        for name in AgentFactory._AGENT_MAP:
            if getattr(name, "value", name) == harness:
                return AgentFactory.get_agent_class(name)
    raise LaunchOptionRefused(f"{harness} is not a pinned Harbor agent")


def _scalar(value: Any) -> Scalar | None:
    return value if isinstance(value, str | int | bool) else None


def _option_from_field(name: str, field: Any) -> LaunchOption | None:
    """A launch option for one scalar options-model field (flag, env or one the
    adapter reads itself), or ``None`` for a field that is not a scalar."""
    from harbor.agents.options import cli_annotation, env_annotation

    if cli_annotation(field) is not None:
        source = "cli_flag"
    elif env_annotation(field) is not None:
        source = "env_var"
    else:
        source = "agent_option"
    annotation = field.annotation
    if get_origin(annotation) in (Union, types.UnionType):
        members = [a for a in get_args(annotation) if a is not type(None)]
        annotation = members[0] if len(members) == 1 else None
    choices: tuple[str, ...] = ()
    if get_origin(annotation) is Literal:
        kind, choices = "enum", tuple(str(c) for c in get_args(annotation))
    elif annotation in (bool, int, str):
        kind = annotation.__name__
    else:
        return None
    default = None if field.is_required() else _scalar(field.default)
    return LaunchOption(
        name=name,
        kind=cast(LaunchOptionKind, kind),
        choices=choices,
        default=default,
        source=source,  # type: ignore[arg-type]
    )


def declared_launch_options(agent_class: type[Any]) -> tuple[LaunchOption, ...]:
    """The agent's ``options_model`` fields bound to a flag or variable, then its
    legacy ``CLI_FLAGS`` and ``ENV_VARS``; first name wins."""
    options: dict[str, LaunchOption] = {}
    model = getattr(agent_class, "options_model", None)
    for name, field in (getattr(model, "model_fields", None) or {}).items():
        option = _option_from_field(name, field)
        if option is not None:
            options[name] = option
    for source, attr in (("cli_flag", "CLI_FLAGS"), ("env_var", "ENV_VARS")):
        for descriptor in getattr(agent_class, attr, None) or ():
            name = getattr(descriptor, "kwarg", None)
            kind = getattr(descriptor, "type", "str")
            if not isinstance(name, str) or name in options:
                continue
            if kind not in ("str", "int", "bool", "enum"):
                continue
            options[name] = LaunchOption(
                name=name,
                kind=cast(LaunchOptionKind, kind),
                choices=tuple(
                    str(c) for c in (getattr(descriptor, "choices", None) or ())
                ),
                default=_scalar(getattr(descriptor, "default", None)),
                source=source,  # type: ignore[arg-type]
            )
    return tuple(options.values())


def _passthrough_bound(option: LaunchOption) -> LaunchOption:
    """A free string the agent forwards untouched becomes an enum over the picked
    model's catalog field, with no vocabulary of its own; other options pass as is."""
    field = PASSTHROUGH_CATALOG_BINDINGS.get(option.name)
    if field is None or option.kind != "str":
        return option
    # Read-back keeps these values: every tier OpenRouter lists (7 spellings on 209 of
    # 464 models, 2026-10-28) is in `PUBLIC_REASONING_EFFORTS`, so
    # `explicit_reasoning_effort` needs no choices here (PR 1241 review).
    return LaunchOption(
        name=option.name,
        kind="enum",
        source=option.source,
        catalog_field=field,
        required=field == CATALOG_EFFORTS,
    )


def _own_levels_required(option: LaunchOption) -> LaunchOption:
    """A CLI's own closed list of reasoning levels is chosen from, like a model's."""
    if option.name == EFFORT_OPTION and option.kind == "enum" and option.choices:
        return replace(option, required=True)
    return option


@cache
def launch_options_for(harness: str) -> tuple[LaunchOption, ...]:
    """Declared options of a pinned agent, with the provider row's catalog
    bindings applied."""
    agent_class = _agent_class(harness)
    declared = list(declared_launch_options(agent_class))
    row = provider_row_for_harness(harness)
    bindings = dict(row.catalog_option_bindings) if row is not None else {}
    # These agents reach OpenRouter only through the gateway, which admits an effort
    # against the model's fresh tiers: none lists openrouter in
    # `PINNED_HARNESS_PROVIDER_SUPPORT`, so no direct own-key OpenRouter target is
    # offered for submit to refuse (PR 1241 review).
    if row is None and harness in PASSTHROUGH_EFFORT_HARNESSES:
        declared = [_passthrough_bound(option) for option in declared]
    names = {option.name for option in declared}
    accepted = set(inspect.signature(agent_class.__init__).parameters)
    accepted |= set(
        getattr(getattr(agent_class, "options_model", None), "model_fields", {})
    )
    for name, target_field in bindings.items():
        if name not in names and name in accepted:
            # A constructor kwarg Harbor renders as a flag itself (agy's
            # `reasoning_effort` becomes `--effort`), so CLI_FLAGS never lists it.
            kind: LaunchOptionKind = (
                "int" if target_field == CATALOG_CONTEXT_WINDOWS else "enum"
            )
            declared.append(LaunchOption(name=name, kind=kind, source="cli_flag"))
    bound: list[LaunchOption] = []
    for option in declared:
        field = bindings.get(option.name)
        if field is None:
            bound.append(_own_levels_required(option))
            continue
        assert row is not None
        is_effort = field == CATALOG_EFFORTS
        bound.append(
            LaunchOption(
                name=option.name,
                kind="enum" if is_effort else option.kind,
                choices=tuple(sorted(row.effort_values)) if is_effort else (),
                default=None,
                source=option.source,
                catalog_field=field,
                required=is_effort,
            )
        )
    return tuple(bound)


def user_facing_launch_options(
    harness: str, policy: LaunchOptionPolicy = LAUNCH_OPTION_POLICY
) -> tuple[LaunchOption, ...]:
    """The options a caller may set: declared, admitted by policy, and not a kwarg
    the agent's compaction setting fills (that one stays platform-owned)."""
    from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT

    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(harness)
    owned = set(row.compaction.kwargs) if row and row.compaction else set()
    provider = provider_row_for_harness(harness)
    # Review (2026-11-17), shown invalid: empty effort_values is the registry fact.
    # A row that lists levels still shows the control; cursor's ids already name theirs.
    listed_effort = provider is not None and not provider.effort_values
    return tuple(
        o
        for o in launch_options_for(harness)
        if policy.admits(o)
        and o.name not in owned
        and not (listed_effort and o.name == EFFORT_OPTION)
    )


def effort_option(
    harness: str, gateway_provider: str | None = None
) -> LaunchOption | None:
    """The option naming *harness*'s level, direct or through *gateway_provider*'s
    gateway route; None when its CLI cannot be told one there."""
    return next(
        (
            option
            for option in user_facing_launch_options(harness)
            if (
                option.required
                if gateway_provider is None
                else gateway_provider in option.gateway_providers
            )
        ),
        None,
    )


def takes_a_tier(option: LaunchOption, efforts: Sequence[str]) -> bool:
    """Whether a model's tiers include one this launch option can name."""
    return bool(set(efforts) & set(option.choices) if option.choices else efforts)


def plugin_launch_options(harness: str) -> tuple[LaunchOption, ...]:
    """The options a plugin card offers: the harness's own, and its pinned row's levels
    where Harbor types the effort as a free string (OpenCode's variant)."""
    options = user_facing_launch_options(harness)
    row = pinned_cli(harness)
    levels = row.run.efforts if row is not None and row.run is not None else ()
    if not levels or any(option.name == EFFORT_OPTION for option in options):
        return options
    effort = LaunchOption(EFFORT_OPTION, "enum", choices=levels)
    return (*options, _own_levels_required(effort))


def spelled_scalar(value: Any) -> Any:
    """The typed value a spelling stands for: ``"true"``/``"false"`` (any case,
    unpadded) and ``-?[0-9]+`` (padding allowed); anything else is returned as is."""
    if not isinstance(value, str):
        return value
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    if _INT_SPELLING.fullmatch(value.strip()):
        return int(value.strip())
    return value


def _coerce(
    option: LaunchOption, value: Any, policy: LaunchOptionPolicy = LAUNCH_OPTION_POLICY
) -> Scalar:
    if option.kind == "bool":
        if isinstance(spelled := spelled_scalar(value), bool):
            return spelled
    elif option.kind == "int":
        spelled = spelled_scalar(value)
        if isinstance(spelled, int) and not isinstance(spelled, bool):
            low, high = policy.int_range
            if not low <= spelled <= high:
                raise LaunchOptionRefused(
                    f"launch option {option.name} is outside its safe range"
                )
            return spelled
    elif option.kind == "enum":
        # A pass-through binding has no vocabulary of its own: the catalog narrows it.
        unlisted = not option.choices and option.catalog_field is not None
        if isinstance(value, str) and (value in option.choices or (unlisted and value)):
            return value
    elif isinstance(value, str):
        return value
    raise LaunchOptionRefused(f"launch option {option.name} does not accept this value")


def _options_model_refuses(harness: str, name: str, value: Scalar) -> bool:
    """Whether the agent's own `options_model` field rejects this value, so Harbor's
    bounds (pi `max_turns` >= 1) refuse at admission rather than at preflight."""
    from typing import Annotated

    from pydantic import TypeAdapter, ValidationError

    model = getattr(_agent_class(harness), "options_model", None)
    field = (getattr(model, "model_fields", None) or {}).get(name)
    if field is None:
        return False
    # `Annotated` needs at least one annotation; a plain field validates its type alone.
    annotated = (
        Annotated[field.annotation, *field.metadata]
        if field.metadata
        else field.annotation
    )
    try:
        TypeAdapter(annotated).validate_python(value)
    except ValidationError:
        return True
    return False


def harbor_takes_effort(harness: str, effort: str) -> bool:
    """Whether Harbor's own class for *harness* starts with this effort, listed or not;
    one it refuses would end the trial before the CLI runs."""
    capabilities = getattr(_agent_class(harness), "capabilities", None)
    return bool(
        getattr(capabilities, "reasoning_effort", False)
    ) and not _options_model_refuses(harness, EFFORT_OPTION, effort)


def name_says_effort(harness: str, model: str, effort: str) -> bool:
    """Whether *model* already names this effort: a provider with no effort values of
    its own (Cursor) lists a name per level, and Harbor would add it a second time."""
    row = provider_row_for_harness(harness)
    return row is not None and not row.effort_values and model.endswith(f"-{effort}")


def catalog_choices_for(
    models: Sequence[CatalogModel],
) -> dict[str, tuple[Scalar, ...]]:
    """The catalog values every given model offers, by bound field: one model's own
    values, else what all of a fan-out share, in the first model's order."""
    if not models:
        return {CATALOG_EFFORTS: (), CATALOG_CONTEXT_WINDOWS: ()}
    first, rest = models[0], models[1:]
    return {
        CATALOG_EFFORTS: tuple(
            value
            for value in dict.fromkeys(first.efforts)
            if all(value in model.efforts for model in rest)
        ),
        CATALOG_CONTEXT_WINDOWS: tuple(
            value
            for value in dict.fromkeys(first.context_windows)
            if all(value in model.context_windows for model in rest)
        ),
    }


def admit_launch_options(
    harness: str,
    values: Mapping[str, Any],
    *,
    catalog_choices: Mapping[str, Sequence[Scalar]] | None = None,
    policy: LaunchOptionPolicy = LAUNCH_OPTION_POLICY,
    gateway_provider: str | None = None,
) -> dict[str, Scalar]:
    """Admit ``agents[].kwargs`` for one harness or refuse. ``catalog_choices`` narrows
    a bound option to the model's tiers or windows (empty = none, absent = unknown)."""
    offered = {o.name: o for o in user_facing_launch_options(harness, policy)}
    admitted: dict[str, Scalar] = {}
    for name, value in values.items():
        option = offered.get(name)
        if option is None:
            raise LaunchOptionRefused(f"{harness} does not accept launch option {name}")
        if gateway_provider is not None:
            if gateway_provider not in option.gateway_providers:
                raise LaunchOptionRefused(
                    f"{harness} does not accept launch option {name} "
                    "on this gateway route"
                )
            if value not in (catalog_choices or {}).get(CATALOG_EFFORTS, ()):
                raise LaunchOptionRefused(
                    f"launch option {name} is not offered for the picked model"
                )
        coerced = _coerce(option, value, policy)
        # Enum bindings replace Harbor's vocabulary; scalar bounds (ge=1) still hold.
        if (
            option.catalog_field is None or option.kind != "enum"
        ) and _options_model_refuses(harness, name, coerced):
            raise LaunchOptionRefused(
                f"launch option {name} does not accept this value"
            )
        if (
            option.catalog_field is not None
            and catalog_choices is not None
            and option.catalog_field in catalog_choices
            and coerced not in catalog_choices[option.catalog_field]
        ):
            raise LaunchOptionRefused(
                f"launch option {name} is not offered for the picked model"
            )
        admitted[name] = coerced
    return admitted
