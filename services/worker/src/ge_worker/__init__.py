"""ge-worker -- the durable job service (SPEC 8.7).

    submit -> admit -> run via ge_core's JobRunner -> poll -> ingest

Harbor owns everything inside a run: fan-out, concurrency, retries, pass@k,
aggregation. This service owns durability around it -- accepting the job,
surviving a restart, refusing work over budget, and landing results in tables
that outlive the process that produced them.

    store.py        row transitions in Postgres, fenced on `workflow_run_id`
    ingest.py       JobResult -> category A tables
    service.py      the steps each `JobWorkflow` runs as activities
    workflows/      the job, dispatcher and housekeeping workflows
"""

from ge_core.grpc_logging import quiet_grpc_info_logs

# Before any submodule: temporalio and the Google clients import grpc.
quiet_grpc_info_logs()

from ge_worker.settings import WorkerSettings, get_worker_settings  # noqa: E402

__all__ = ["WorkerSettings", "get_worker_settings"]
