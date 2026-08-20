"""Domain models.

Storage strategy differs by who *owns* a record (SPEC 7.1), and the modules
here are grouped by that rather than by feature:

    category A -- Harbor authors it, we receive it     trial
    category B -- we author and mutate it              user, review, grading,
                                                       catalog, market
    category C -- content-addressed blob + thin index  task

The heuristic, worth repeating because getting it backwards is expensive in
both directions: jsonb for records that arrive validated from outside and never
change; ordinary columns with real foreign keys for anything we write,
constrain, or join on.
"""

from ge_core.models.agent_roster import (
    CREDENTIALLESS_NATIVE_AGENTS,
    HARBOR_0_21_NATIVE_AGENT_NAMES,
    AgentAvailability,
    ModelCatalogState,
    NativeAgentDefinition,
)
from ge_core.models.catalog import (
    AppDefinition,
    ComponentKind,
    CredentialRequirement,
    McpToolSummary,
    McpTransport,
    RegistryComponent,
    SecurityReviewState,
)
from ge_core.models.common import Digest, UsdCents
from ge_core.models.grading import CalibrationPoint, CalibrationSummary, GtGrade
from ge_core.models.market import (
    AccessGrant,
    AccessSource,
    LedgerEntry,
    LedgerEntryKind,
    LicenseKind,
    Listing,
    ListingState,
    Rfq,
    RfqState,
    RfqSubmission,
    RfqSubmissionState,
    VerificationStandard,
)
from ge_core.models.review import (
    ALLOWED_TRANSITIONS,
    Review,
    ReviewComment,
    ReviewDecision,
    ReviewState,
    Submission,
    SubmissionTarget,
    SubmissionTargetError,
    can_transition,
    validate_submission_target,
)
from ge_core.models.task import (
    GateCredentialPolicy,
    GateError,
    GateOutcome,
    GateRung,
    TaskRecord,
    ValidityGateResult,
    gate_outcome,
    gate_passed,
)
from ge_core.models.trial import RewardStatus, TrialRecord, TrialReward
from ge_core.models.user import (
    Capability,
    Contributor,
    ContributorStatus,
    Identity,
    Role,
    User,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "AgentAvailability",
    "CREDENTIALLESS_NATIVE_AGENTS",
    "AccessGrant",
    "AccessSource",
    "AppDefinition",
    "CalibrationPoint",
    "CalibrationSummary",
    "Capability",
    "ComponentKind",
    "Contributor",
    "ContributorStatus",
    "CredentialRequirement",
    "Digest",
    "GateCredentialPolicy",
    "GateError",
    "GateOutcome",
    "GateRung",
    "GtGrade",
    "HARBOR_0_21_NATIVE_AGENT_NAMES",
    "Identity",
    "LedgerEntry",
    "LedgerEntryKind",
    "LicenseKind",
    "Listing",
    "ListingState",
    "McpToolSummary",
    "McpTransport",
    "ModelCatalogState",
    "NativeAgentDefinition",
    "RegistryComponent",
    "Review",
    "ReviewComment",
    "ReviewDecision",
    "RewardStatus",
    "ReviewState",
    "Rfq",
    "RfqState",
    "RfqSubmission",
    "RfqSubmissionState",
    "Role",
    "SecurityReviewState",
    "Submission",
    "SubmissionTarget",
    "SubmissionTargetError",
    "TaskRecord",
    "TrialRecord",
    "TrialReward",
    "User",
    "UsdCents",
    "ValidityGateResult",
    "VerificationStandard",
    "can_transition",
    "gate_outcome",
    "gate_passed",
    "validate_submission_target",
]
