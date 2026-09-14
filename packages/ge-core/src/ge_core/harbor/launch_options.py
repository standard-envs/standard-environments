"""Launch options projected from the pinned Harbor agents' own declarations.

Each installed Harbor agent declares its tunables as ``CLI_FLAGS`` / ``ENV_VARS``
descriptors; this module reads them, applies one user-facing policy, and admits
``agents[].kwargs`` values against them (launch-options ticket, 2026-09-14).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Any, Literal, cast

from ge_core.harbor.custom_agents import custom_agent_binding, load_custom_agent_class
from ge_core.models.model_providers import MODEL_PROVIDERS, ModelProvider

__all__ = [
    "LAUNCH_OPTION_POLICY",
    "LaunchOption",
    "LaunchOptionPolicy",
    "LaunchOptionRefused",
    "admit_launch_options",
    "declared_launch_options",
    "launch_options_for",
    "provider_row_for_harness",
    "user_facing_launch_options",
]

LaunchOptionKind = Literal["str", "int", "bool", "enum"]
Scalar = str | int | bool

#: The catalog field a bound option's choices come from (the only one today).
CATALOG_EFFORTS = "efforts"


class LaunchOptionRefused(ValueError):
    """A launch option or value the pinned agent, the policy, or the catalog rejects."""


@dataclass(frozen=True, slots=True)
class LaunchOption:
    """One agent tunable as Harbor declares it, kind-normalised for callers."""

    name: str
    kind: LaunchOptionKind
    choices: tuple[str, ...] = ()
    default: Scalar | None = None
    source: Literal["cli_flag", "env_var"] = "cli_flag"
    #: Set when the provider row binds the option to a catalog field (`efforts`).
    catalog_field: str | None = None


@dataclass(frozen=True, slots=True)
class LaunchOptionPolicy:
    """What is user-facing: kinds allowed by default, names denied until reviewed,
    and free-string names explicitly allowed (a catalog binding also allows one)."""

    allowed_kinds: frozenset[str] = frozenset({"enum", "bool", "int"})
    denied_names: frozenset[str] = frozenset()
    allowed_str_names: frozenset[str] = frozenset()

    def admits(self, option: LaunchOption) -> bool:
        if option.name in self.denied_names:
            return False
        if option.catalog_field is not None:
            return True
        if option.kind == "str":
            return option.name in self.allowed_str_names
        return option.kind in self.allowed_kinds


#: Denied by name: command, path, package, and permission shaped flags stay off
#: until each is reviewed; cost limits wait for the meter rule.
LAUNCH_OPTION_POLICY = LaunchOptionPolicy(
    denied_names=frozenset(
        {
            "allowed_tools",
            "config_file",
            "cost_limit",
            "disallowed_tools",
            "guidelines_filename",
            "max_budget_usd",
            "max_price",
            "nat_repo",
            "openclaw_agent_id",
            "per_instance_cost_limit",
            "permission_mode",
            "sandbox",
            "test_cmd",
            "total_cost_limit",
            "workflow_package",
        }
    ),
)


def provider_row_for_harness(harness: str) -> ModelProvider | None:
    """The provider row that names this harness, if any (codex, claude-code, ...)."""
    return next(
        (row for row in MODEL_PROVIDERS.values() if row.harness == harness), None
    )


def _agent_class(harness: str) -> type[Any]:
    binding = custom_agent_binding(harness)
    if binding is not None:
        return load_custom_agent_class(binding)
    from harbor.agents.factory import AgentFactory

    for name in AgentFactory._AGENT_MAP:
        if getattr(name, "value", name) == harness:
            return AgentFactory.get_agent_class(name)
    raise LaunchOptionRefused(f"{harness} is not a pinned Harbor agent")


def _scalar(value: Any) -> Scalar | None:
    return value if isinstance(value, str | int | bool) else None


def declared_launch_options(agent_class: type[Any]) -> tuple[LaunchOption, ...]:
    """Harbor's ``CLI_FLAGS`` then ``ENV_VARS`` of one agent class, first name wins."""
    options: dict[str, LaunchOption] = {}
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


@cache
def launch_options_for(harness: str) -> tuple[LaunchOption, ...]:
    """Declared options of a pinned agent, with the provider row's catalog
    bindings applied (a bound option becomes an enum over the row's vocabulary)."""
    declared = declared_launch_options(_agent_class(harness))
    row = provider_row_for_harness(harness)
    bindings = dict(row.catalog_option_bindings) if row is not None else {}
    bound: list[LaunchOption] = []
    for option in declared:
        field = bindings.get(option.name)
        if field is None:
            bound.append(option)
            continue
        assert row is not None
        bound.append(
            LaunchOption(
                name=option.name,
                kind="enum",
                choices=tuple(sorted(row.effort_values)),
                default=None,
                source=option.source,
                catalog_field=field,
            )
        )
    return tuple(bound)


def user_facing_launch_options(
    harness: str, policy: LaunchOptionPolicy = LAUNCH_OPTION_POLICY
) -> tuple[LaunchOption, ...]:
    """The options a caller may set: declared by the agent and admitted by policy."""
    return tuple(o for o in launch_options_for(harness) if policy.admits(o))


def _coerce(option: LaunchOption, value: Any) -> Scalar:
    if option.kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
    elif option.kind == "int":
        if isinstance(value, bool):
            pass
        elif isinstance(value, int):
            return value
        elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value)
    elif option.kind == "enum":
        if isinstance(value, str) and value in option.choices:
            return value
    elif isinstance(value, str):
        return value
    raise LaunchOptionRefused(f"launch option {option.name} does not accept this value")


def admit_launch_options(
    harness: str,
    values: Mapping[str, Any],
    *,
    catalog_choices: Mapping[str, Sequence[str]] | None = None,
    policy: LaunchOptionPolicy = LAUNCH_OPTION_POLICY,
) -> dict[str, Scalar]:
    """Coerce and admit ``agents[].kwargs`` for one harness, or refuse.

    ``catalog_choices`` narrows a catalog-bound option to the picked model's own
    list (an empty list means the model offers none); absent means unknown.
    """
    offered = {o.name: o for o in user_facing_launch_options(harness, policy)}
    admitted: dict[str, Scalar] = {}
    for name, value in values.items():
        option = offered.get(name)
        if option is None:
            raise LaunchOptionRefused(f"{harness} does not accept launch option {name}")
        coerced = _coerce(option, value)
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
