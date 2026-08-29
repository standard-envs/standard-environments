---
type: schema
title: "Schema: Agent Roster and Harness Interface Contract"
description: "JSON contract and Pydantic schema for the /agents endpoint response, harness metadata, and model route capabilities."
resource: "packages/ge-core/src/ge_core/models/agent_roster.py"
tags:
  - schema
  - agent-roster
  - harbor-harness
  - provider-routes
  - api-contract
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - "services/api/openapi.json"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - "docs/harbor-harness-provider-matrix.md"
---

# Schema: Agent Roster and Harness Interface Contract

## Contract Overview

The `/api/v1/agents` endpoint provides the authoritative catalog of available agent harnesses in Harbor 0.21.0, detailing their supported model providers, credential requirements, and availability status.

## Pydantic Data Models (`ge_core.models.agent_roster`)

```python
from typing import Literal
from pydantic import BaseModel, Field


class AgentHarnessItem(BaseModel):
    """Metadata descriptor for an individual Harbor agent harness."""

    harness_id: str = Field(..., description="Unique slug (e.g. 'grok-build', 'codex')")
    name: str = Field(..., description="Human-readable display name")
    description: str = Field(..., description="Summary of harness architecture")
    supported_providers: list[str] = Field(
        ..., description="Supported provider keys ('openrouter', 'openai', 'anthropic')"
    )
    model_name_format: str = Field(
        ...,
        description="Model string separator ('slash' for 'a/b' or 'colon' for 'a:b')",
    )
    credential_channel: Literal["connection", "agent_env", "host_env"] = Field(
        ..., description="Channel used to inject auth tokens into the agent runtime"
    )
    available: bool = Field(
        ..., description="Whether harness is verified for sandbox execution in GE"
    )
    unavailable_reason: str | None = Field(
        None, description="Reason harness is disabled if available is false"
    )
    source_proof_sha: str = Field(
        ..., description="Git commit SHA proving static provider gate verification"
    )


class AgentRosterResponse(BaseModel):
    """Response payload for GET /api/v1/agents."""

    total_agents: int
    agents: list[AgentHarnessItem]
```

## Example API JSON Response

```json
{
  "total_agents": 40,
  "agents": [
    {
      "harness_id": "grok-build",
      "name": "Grok-Build Agent",
      "description": "Autonomous CLI developer agent powered by xAI and OpenRouter",
      "supported_providers": ["openrouter", "xai", "openai"],
      "model_name_format": "slash",
      "credential_channel": "agent_env",
      "available": true,
      "unavailable_reason": null,
      "source_proof_sha": "a1b2c3d4e5f6..."
    }
  ]
}
```
