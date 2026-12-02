from __future__ import annotations

from uuid import UUID, uuid4

from ge_api.db.tables import (
    Trial,
)
from ge_core.models.market import CredentialSource


def _trial(
    *,
    trial_id: UUID | None = None,
    job_id: UUID | None = None,
    version: str | None = "1.2.3",
    credential_source: CredentialSource = CredentialSource.BYO_API_KEY,
) -> Trial:
    return Trial(
        trial_id=trial_id or uuid4(),
        job_id=job_id,
        trial_name="historical",
        task_name="org/task",
        agent_name="codex",
        model_name="gpt-5.5",
        model_provider="openai",
        submitted_by="dev-admin",
        credential_source=credential_source,
        harbor_payload={
            "agent_info": {
                "name": "codex",
                "version": version,
                "model_info": {"provider": "openai", "name": "gpt-5.5"},
            },
            "config": {
                "agent": {
                    "kwargs": {
                        "reasoning_effort": "xhigh",
                        "web_search": "live",
                    }
                }
            },
        },
    )
