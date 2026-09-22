"""Every table, grouped by SPEC 7.1 storage category.

The file layout *is* the D11 seam. Delete `identity`, `review`, `grading`,
`market`, `catalog`, `ledger`, and `jobs` -- everything in category B -- and
what remains is a plain Harbor installation with an index in front of it. That
is the stated test for whether Harbor is still the first-class citizen, and it
is checkable by reading the imports below rather than by argument.

    category A   harbor.py   jsonb payload + promoted columns
    category B   the rest    normalized columns, real FKs, no jsonb
    category C   tasks.py    digest + thin index row; content in object storage
"""

from ge_api.db.base import Base
from ge_api.db.tables.authoring import (
    DRAFT_REVISION_APPEND_ONLY_TRIGGER,
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    DraftRevisionRun,
    TaskDraft,
)
from ge_api.db.tables.aws_batch import (
    AwsAllocation,
    AwsAllocationInstance,
    AwsAllocationSlot,
)
from ge_api.db.tables.canonical_datasets import (
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    ImportAttempt,
)
from ge_api.db.tables.catalog import (
    CatalogApp,
    CatalogAppCredential,
    CatalogAppDomain,
    CatalogAppTool,
    EnvironmentImage,
    EnvironmentImageContractCheck,
    ImageBuildSpec,
    ImageBuildSpecMcp,
    McpIntake,
    RegistryComponent,
    TaskEnvironmentImage,
)
from ge_api.db.tables.cli_job_imports import (
    CLI_TASK_RUN,
    CLI_TRIAL_ANALYSIS,
    CliJobImport,
)
from ge_api.db.tables.credentials import UserCredential
from ge_api.db.tables.dataset_pipelines import (
    DatasetPipelineDefinition,
    DatasetPipelineRun,
)
from ge_api.db.tables.dataset_private_apps import (
    CanonicalDatasetPrivateComponent,
    DatasetPrivateApp,
    DatasetPrivateAppCredential,
    DatasetPrivateAppTool,
)
from ge_api.db.tables.diagnostics import (
    DiagnosticModelSet,
    DiagnosticModelSetMember,
    DiscriminationEvidence,
    DiscriminationResult,
    DiscriminationRun,
    FailureAttribution,
    FailureAttributionRun,
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    HintCurvePoint,
    HintCurvePointEvidence,
    HintCurveRun,
    HintCurveSummary,
)
from ge_api.db.tables.endpoints import EndpointModel, ModelEndpoint, RelaySlot
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.db.tables.grading import (
    CalibrationPoint,
    CalibrationSummary,
    GtGrade,
    TrialCriterionResult,
)
from ge_api.db.tables.harbor import (
    UNKNOWN_PROVIDER,
    Agent,
    Dataset,
    Job,
    Model,
    Trial,
    TrialAnalysis,
    TrialReward,
)
from ge_api.db.tables.identity import (
    Contributor,
    ContributorDomain,
    Identity,
    IdentityDeletion,
    IdentityEventCursor,
    User,
    UserCapability,
)
from ge_api.db.tables.jobs import (
    JobCredential,
    JobEnv,
    JobLogRedactionContext,
    JobLogRedactionCredential,
    JobProviderPhase,
    JobSandboxImage,
    JobSubmission,
)
from ge_api.db.tables.ledger import (
    LEDGER_APPEND_ONLY_TRIGGER,
    CostAttribution,
    LedgerEntry,
)
from ge_api.db.tables.market import (
    AccessGrant,
    Listing,
    ListingDomainTag,
    ListingSampleTask,
    Rfq,
    RfqDomainTag,
    RfqRequiredApp,
    RfqRequiredCriterionKind,
    RfqSubmission,
)
from ge_api.db.tables.model_routes import JobModelRoute, JobModelTarget
from ge_api.db.tables.review import Review, ReviewComment, Submission
from ge_api.db.tables.run_groups import (
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupEnv,
    RunGroupJob,
    RunGroupOperatorRetryReason,
    RunGroupOperatorRetryRequest,
    RunGroupPlacementDecision,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
)
from ge_api.db.tables.run_purges import RunPurge, RunPurgeJobOutcome
from ge_api.db.tables.runner_image_builds import RunnerImageBuild
from ge_api.db.tables.task_taxonomy import (
    TaskTaxonomyAlias,
    TaskTaxonomySuggestion,
    TaskTaxonomyTerm,
)
from ge_api.db.tables.tasks import (
    LISTING_PROVENANCE_TRIGGER,
    TASK_VISIBILITY_TRIGGER,
    Task,
    TaskShare,
    ValidityGateResult,
    ValidityGateRun,
)

__all__ = [
    "AwsAllocation",
    "AwsAllocationInstance",
    "AwsAllocationSlot",
    "DRAFT_REVISION_APPEND_ONLY_TRIGGER",
    "LEDGER_APPEND_ONLY_TRIGGER",
    "LISTING_PROVENANCE_TRIGGER",
    "TASK_VISIBILITY_TRIGGER",
    "UNKNOWN_PROVIDER",
    "AccessGrant",
    "Agent",
    "Base",
    "CalibrationPoint",
    "CalibrationSummary",
    "CLI_TASK_RUN",
    "CLI_TRIAL_ANALYSIS",
    "CanonicalDatasetComponent",
    "CanonicalDatasetPrivateComponent",
    "CanonicalDatasetPublication",
    "CanonicalDatasetTask",
    "CliJobImport",
    "CatalogApp",
    "CatalogAppCredential",
    "CatalogAppDomain",
    "CatalogAppTool",
    "Contributor",
    "ContributorDomain",
    "CostAttribution",
    "Dataset",
    "DatasetPrivateApp",
    "DatasetPrivateAppCredential",
    "DatasetPrivateAppTool",
    "DatasetPipelineDefinition",
    "DatasetPipelineRun",
    "DraftRevision",
    "DraftRevisionRun",
    "DraftRevisionGateResult",
    "DraftQualityCheckRun",
    "DiagnosticModelSet",
    "DiagnosticModelSetMember",
    "DiscriminationEvidence",
    "DiscriminationResult",
    "DiscriminationRun",
    "EndpointModel",
    "EnvironmentImage",
    "EnvironmentImageContractCheck",
    "FailureAttribution",
    "FailureAttributionRun",
    "GateHistory",
    "GateHistoryRung",
    "GateHistoryTrial",
    "GtGrade",
    "Identity",
    "IdentityDeletion",
    "IdentityEventCursor",
    "HintCurvePoint",
    "HintCurvePointEvidence",
    "HintCurveRun",
    "HintCurveSummary",
    "ImageBuildSpec",
    "ImageBuildSpecMcp",
    "ImportAttempt",
    "Job",
    "JobCredential",
    "JobEnv",
    "JobLogRedactionContext",
    "JobLogRedactionCredential",
    "JobGatewayRoute",
    "JobModelRoute",
    "JobModelTarget",
    "JobProviderPhase",
    "JobSandboxImage",
    "JobSubmission",
    "LedgerEntry",
    "Listing",
    "ListingDomainTag",
    "ListingSampleTask",
    "McpIntake",
    "Model",
    "ModelEndpoint",
    "RegistryComponent",
    "RelaySlot",
    "Review",
    "ReviewComment",
    "RunnerImageBuild",
    "RunGroup",
    "RunGroupAttemptCurrentExecution",
    "RunGroupAttemptExecution",
    "RunGroupAttemptInitialJob",
    "RunGroupAttemptRetryRequest",
    "RunGroupAttemptSlot",
    "RunGroupEnv",
    "RunGroupJob",
    "RunGroupOperatorRetryRequest",
    "RunGroupOperatorRetryReason",
    "RunGroupPlacementDecision",
    "RunGroupSampleOrdinal",
    "RunGroupTarget",
    "RunGroupTask",
    "RunPurge",
    "RunPurgeJobOutcome",
    "Rfq",
    "RfqDomainTag",
    "RfqRequiredApp",
    "RfqRequiredCriterionKind",
    "RfqSubmission",
    "Submission",
    "Task",
    "TaskDraft",
    "TaskEnvironmentImage",
    "TaskShare",
    "TaskTaxonomyAlias",
    "TaskTaxonomySuggestion",
    "TaskTaxonomyTerm",
    "Trial",
    "TrialAnalysis",
    "TrialCriterionResult",
    "TrialReward",
    "User",
    "UserCredential",
    "UserCapability",
    "ValidityGateResult",
    "ValidityGateRun",
]
