"""ge-worker -- the durable job service (SPEC 8.7).

    submit -> queue -> run via ge_core's JobRunner -> poll -> ingest

Harbor owns everything inside a run: fan-out, concurrency, retries, pass@k,
aggregation. This service owns durability around it -- accepting the job,
surviving a restart, refusing work over budget, and landing results in tables
that outlive the process that produced them.

    store.py     the queue, in Postgres: lease / ack / nack / reclaim
    ingest.py    JobResult -> category A tables
    service.py   the lifecycle loop
"""

from ge_worker.settings import WorkerSettings, get_worker_settings

__all__ = ["WorkerSettings", "get_worker_settings"]
