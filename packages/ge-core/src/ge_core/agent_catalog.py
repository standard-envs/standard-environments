"""Maintained source inventory. Catalog status never authorizes execution."""

from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AgentCatalogItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    family: str
    origin: Literal["benchmark_native", "harbor_native"]
    description: str
    upstream_url: str
    upstream_revision: str
    source_paths: list[str]
    license: str
    benchmark_ids: list[str]
    status: Literal["discovered", "adapting", "validated", "blocked"]
    blockers: list[str]
    runtime_requirements: list[str]
    evidence: list[str]
    docs_path: str
    variants: list[str] = Field(default_factory=list)


class AgentCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    items: list[AgentCatalogItem]

    @model_validator(mode="after")
    def unique_ids(self) -> "AgentCatalog":
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("duplicate agent catalog identity")
        return self


def load_agent_catalog() -> AgentCatalog:
    """Read wheel data, or the canonical OKF file in an editable checkout.

    No working-directory lookup or external source checkout is needed in a
    deployed service. Missing or malformed data fails visibly, never as an
    apparently empty successful inventory.
    """
    packaged = files("ge_core").joinpath("data/agent_catalog.json")
    if packaged.is_file():
        payload = packaged.read_text(encoding="utf-8")
    else:
        source = Path(__file__).resolve().parents[4] / "okf/agents/catalog.json"
        payload = source.read_text(encoding="utf-8")
    return AgentCatalog.model_validate_json(payload)
