"""Launch option data shared by registry discovery and the Batch renderer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ge_cli_core.models.model_providers import MODEL_PROVIDERS

LaunchOptionKind = Literal["str", "int", "bool", "enum"]
Scalar = str | int | bool

#: The launch option that names a run's reasoning level.
EFFORT_OPTION = "reasoning_effort"
#: Gateway providers accepting each harness-declared launch option: every registry row,
#: since every route carries the level upstream (wire check 2026-12-19).
GATEWAY_OPTION_PROVIDERS = {
    EFFORT_OPTION: tuple(
        dict.fromkeys(str(row.credential_provider) for row in MODEL_PROVIDERS.values())
    )
}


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
