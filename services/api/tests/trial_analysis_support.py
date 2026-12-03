"""Stored jobs, analyses, credentials and routes for the trial-analysis tests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from ge_api.db.tables import (
    JobGatewayRoute,
    JobSubmission,
    TrialAnalysis,
    UserCredential,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.runner import RunStatus

USER = "dev-user"
STARTED = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def _job(**fields: Any) -> JobSubmission:
    """A stored Batch job as the source or the analysis of a trial has it."""
    return JobSubmission(
        **{
            "job_id": uuid4(),
            "submitted_by": "dev-admin",
            "status": RunStatus.SUCCEEDED,
            "environment": "gcpbatch",
            "harbor_job_config": {"jobs": []},
            **fields,
        }
    )


def _analysis(**fields: Any) -> TrialAnalysis:
    """A stored analysis of one trial by *goose* on a free model, not yet recorded."""
    return TrialAnalysis(
        **{
            "job_id": uuid4(),
            "source_trial_id": uuid4(),
            "agent": "goose",
            "model": "openrouter/x:free",
            "created_at": STARTED,
            **fields,
        }
    )


def _credential(**fields: Any) -> UserCredential:
    """A stored Anthropic API key, runnable unless *fields* revoke it."""
    return UserCredential(
        **{
            "credential_id": uuid4(),
            "user_id": USER,
            "provider": CredentialProvider.ANTHROPIC,
            "kind": CredentialKind.API_KEY,
            "label": "key",
            "secret_ref": f"ref-{uuid4()}",
            "fingerprint": uuid4().hex,
            "hint": "sk-ant-…4f2a",
            **fields,
        }
    )


def _route(**fields: Any) -> JobGatewayRoute:
    """An unsaved gateway route on the owner's keys for a free model."""
    return JobGatewayRoute(
        **{
            "job_id": uuid4(),
            "gateway_id": "gateway.test",
            "key_alias": f"alias-{uuid4()}",
            "model": "openrouter/x:free",
            "secret_ref": f"secret://{uuid4()}",
            **fields,
        }
    )
