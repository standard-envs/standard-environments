"""Keep job preparation generations separate from shared Temporal build identities."""

import hashlib

RUNNER_IMAGE_POLICY_KEY = "_runner_image_policy"


def preparation_identity(request_workflow_id: str, configured_reference: str) -> str:
    """Pointer changes invalidate job proofs while unchanged tags keep exact pins."""
    pointer = hashlib.sha256(configured_reference.encode()).hexdigest()
    return f"{request_workflow_id}/reference/{pointer}"
