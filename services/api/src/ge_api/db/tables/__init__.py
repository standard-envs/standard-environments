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

from ge_api.analysis_targets import AnalysisTarget
from ge_api.db.base import Base
from ge_api.db.tables.analyses import (
    Analysis,
    AnalysisJob,
    AnalysisSource,
    DeletedAnalysisRun,
    DeletedAnalysisTree,
    PluginSettings,
)
from ge_api.db.tables.authoring import (
    DRAFT_REVISION_APPEND_ONLY_TRIGGER,
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    DraftRevisionRun,
    TaskDraft,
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
from ge_api.db.tables.completed_rounds import CompletedRound
from ge_api.db.tables.credentials import UserCredential
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkTask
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
from ge_api.db.tables.gateway_routes import GatewayLoginModel, JobGatewayRoute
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
    HarnessRegistrySnapshot,
    Job,
    Model,
    Trial,
    TrialAnalysis,
    TrialMetricProjection,
    TrialReward,
    TrialTranscriptProjection,
)
from ge_api.db.tables.harness_library import HarnessVersion
from ge_api.db.tables.harness_releases import HarnessReleaseRow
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
    JobSandboxGpu,
    JobSandboxImage,
    JobSubmission,
    RunnerHandle,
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
    BenchmarkMembershipSnapshot,
    GcpZoneStockout,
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
    RunGroupTaskRevision,
)
from ge_api.db.tables.run_purges import (
    RunPurge,
    RunPurgeJobOutcome,
    RunPurgePreviewToken,
)
from ge_api.db.tables.runner_preparation import RunnerPreparationPolicy
from ge_api.db.tables.task_taxonomy import (
    TaskTaxonomyAlias,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    TaskTaxonomyRegistryTerm,
    TaskTaxonomySuggestion,
    TaskTaxonomyTerm,
)
from ge_api.db.tables.tasks import (
    LISTING_PROVENANCE_TRIGGER,
    TASK_VISIBILITY_TRIGGER,
    Task,
    TaskOwnerTrust,
    TaskShare,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.db.tables.user_cli_models import UserCliModels

__all__ = [
    "SkillActivation",
    "SkillRefinement",
    "HarnessVersion",
    "BenchmarkMembershipSnapshot",
    "TaskQaSession",
    "TaskQaTurn",
    "TaskQaEvent",
    "TaskQaProposal",
    "Analysis",
    "AnalysisJob",
    "AnalysisSource",
    "DeletedAnalysisTree",
    "DeletedAnalysisRun",
    "AnalysisTarget",
    "CompletedRound",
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
    "CustomBenchmark",
    "CustomBenchmarkTask",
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
    "GcpZoneStockout",
    "GtGrade",
    "HarnessReleaseRow",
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
    "GatewayLoginModel",
    "JobGatewayRoute",
    "JobModelRoute",
    "JobModelTarget",
    "JobProviderPhase",
    "JobSandboxGpu",
    "RunnerHandle",
    "RunnerPreparationPolicy",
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
    "RunGroupTaskRevision",
    "RunPurge",
    "RunPurgeJobOutcome",
    "RunPurgePreviewToken",
    "Rfq",
    "RfqDomainTag",
    "RfqRequiredApp",
    "RfqRequiredCriterionKind",
    "RfqSubmission",
    "Submission",
    "SkillOverlay",
    "PluginSettings",
    "Org",
    "OrgMember",
    "UploadSession",
    "UploadSessionFile",
    "GithubInstallationGrant",
    "PromptWorkspace",
    "PromptWorkspaceDraft",
    "PromptWorkspaceFile",
    "RepoBenchmark",
    "RepoImport",
    "RepoImportTask",
    "RepoSource",
    "Skill2EnvGeneration",
    "Skill2EnvShareRequest",
    "Skill2EnvSource",
    "Skill2EnvTaskOrigin",
    "Task",
    "TaskDraft",
    "TaskEnvironmentImage",
    "TaskOwnerTrust",
    "TaskShare",
    "TaskTaxonomyAlias",
    "TaskTaxonomyAssignment",
    "TaskTaxonomyClassificationRun",
    "TaskTaxonomyRegistryTerm",
    "TaskTaxonomySuggestion",
    "TaskTaxonomyTerm",
    "Trial",
    "TrialAnalysis",
    "TrialCriterionResult",
    "TrialMetricProjection",
    "TrialReward",
    "TrialTranscriptProjection",
    "HarnessRegistrySnapshot",
    "User",
    "UserCredential",
    "UserCliModels",
    "UserCapability",
    "ValidityGateResult",
    "ValidityGateRun",
]

from ge_api.db.tables.orgs import Org, OrgMember
from ge_api.db.tables.prompt_workspaces import (
    PromptWorkspace,
    PromptWorkspaceDraft,
    PromptWorkspaceFile,
)
from ge_api.db.tables.repo_sources import (
    GithubInstallationGrant,
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    RepoSource,
)
from ge_api.db.tables.skill2env import (
    Skill2EnvGeneration,
    Skill2EnvShareRequest,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
)
from ge_api.db.tables.skill_overlays import SkillOverlay
from ge_api.db.tables.skill_refinements import SkillActivation, SkillRefinement
from ge_api.db.tables.task_qa import (
    TaskQaEvent,
    TaskQaProposal,
    TaskQaSession,
    TaskQaTurn,
)
from ge_api.db.tables.uploads import UploadSession, UploadSessionFile
