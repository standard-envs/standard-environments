"""Storage settings must remain safe to import during workflow startup."""

from temporalio import workflow
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from ge_worker.workflows.job_workflow import JobWorkflow


async def test_job_workflow_accepts_storage_configuration_in_the_sandbox() -> None:
    """Validate the real workflow imports without connecting to Temporal."""
    SandboxedWorkflowRunner().prepare_workflow(
        workflow._Definition.must_from_class(JobWorkflow)
    )
