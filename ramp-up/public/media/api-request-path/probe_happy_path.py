"""POST /jobs happy path against the REAL ge_api app + local scratch DB.

See the harbor_shim_probe caveat.

Prints the 202 body, then the job_submissions row it wrote, then replay/idempotency
and read-back behaviour.
"""

import asyncio
import json
import os

os.environ["GE_API_DATABASE_URL"] = (
    "postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup_apipath"
)
import harbor_shim_probe  # noqa: F401
import httpx
import psycopg

from ge_api.main import create_app
from ge_core.adapters.factory import build_services

APP = create_app()
APP.state.services = build_services()
DB = psycopg.connect(
    "postgresql://ge:ge@127.0.0.1:62754/ge_test_rampup_apipath", autocommit=True
)


async def req(method, path, body=None, user="dev-contributor"):
    """Send one request to the in-process app as a dev user."""
    h = {"X-Dev-User": user} if user else {}
    t = httpx.ASGITransport(app=APP, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=t, base_url="http://t") as c:
        return await c.request(method, path, json=body, headers=h)


def show(label, r, keys=None):
    """Print a response's status and JSON body, optionally limited to some keys."""
    j = r.json()
    if keys and isinstance(j, dict) and "detail" not in j:
        j = {k: j[k] for k in keys}
    print(f"[{r.status_code}] {label}\n      {json.dumps(j)[:600]}\n")


async def main():
    """Submit a job, print the written row, then replay, read back and refuse."""
    tid = DB.execute(
        "select task_id from tasks where name='probe-task-archived'"
    ).fetchone()[0]
    DB.execute("delete from job_submissions where task_id=%s", (tid,))
    r = await req("POST", "/jobs", {"task_id": str(tid), "agents": ["nop"]})
    print(f"[{r.status_code}] POST /jobs  (full 202 body = JobSubmissionRead)")
    print(json.dumps(r.json(), indent=2))
    print()
    job_id = r.json()["job_id"]
    row = DB.execute(
        "select kind,status,environment,submitted_by,task_id is not null as has_task,"
        "estimated_usd,max_attempts,orchestration,deployment,wait_reason,workflow_run_id,"
        "harbor_job_config from job_submissions where job_id=%s",
        (job_id,),
    ).fetchone()
    names = [
        "kind",
        "status",
        "environment",
        "submitted_by",
        "has_task",
        "estimated_usd",
        "max_attempts",
        "orchestration",
        "deployment",
        "wait_reason",
        "workflow_run_id",
        "harbor_job_config",
    ]
    print("--- job_submissions row actually written (psycopg SELECT) ---")
    for n, v in zip(names, row, strict=False):
        print(f"  {n:16} = {json.dumps(v) if isinstance(v, dict) else v}")
    print()
    show(
        "replay: identical POST /jobs",
        await req("POST", "/jobs", {"task_id": str(tid), "agents": ["nop"]}),
        ["job_id", "status"],
    )
    show(
        "replay with no X-Dev-User header (dev default principal)",
        await req("POST", "/jobs", {"task_id": str(tid), "agents": ["nop"]}, user=None),
        ["job_id", "submitted_by"],
    )
    show(
        "same task, n_attempts=2 while first job is active",
        await req(
            "POST", "/jobs", {"task_id": str(tid), "agents": ["nop"], "n_attempts": 2}
        ),
    )
    show(
        "GET /jobs/{id} as owner",
        await req("GET", f"/jobs/{job_id}"),
        ["job_id", "status", "external_ref", "trial_ids"],
    )
    show(
        "GET /jobs/{id} as dev-lab (not owner)",
        await req("GET", f"/jobs/{job_id}", user="dev-lab"),
    )
    show(
        "POST /jobs/{id}/cancel as dev-lab",
        await req("POST", f"/jobs/{job_id}/cancel", user="dev-lab"),
    )
    n = DB.execute(
        "select count(*) from job_submissions where task_id=%s", (tid,)
    ).fetchone()[0]
    print(f"job_submissions rows for this task after 3 POSTs: {n}")
    print()
    # --- refusals that need a differently configured app ---
    from dataclasses import replace

    from ge_core.adapters.noop_meter import NoopCostMeter
    from ge_core.config import MeterSettings, Settings

    base = APP.state.services
    DB.execute(
        "delete from job_submissions where task_id=%s", (tid,)
    )  # no active job -> reaches the ceiling
    ms = Settings(meter=MeterSettings(default_max_job_usd=0.01))
    APP.state.services = replace(base, meter=NoopCostMeter(ms.meter))
    show(
        "per-job ceiling $0.01, agent=oracle (priced)",
        await req("POST", "/jobs", {"task_id": str(tid), "agents": ["oracle"]}),
    )
    n = DB.execute(
        "select count(*) from job_submissions where task_id=%s", (tid,)
    ).fetchone()[0]
    print(f"rows after the 402: {n}  (get_session rolled the transaction back)")
    print()
    runner = base.settings.runner.model_copy(
        update={"allowed_lanes": frozenset({"gcpbatch"})}
    )
    APP.state.services = replace(
        base, settings=base.settings.model_copy(update={"runner": runner})
    )
    show(
        "deployment allows only gcpbatch; request defaults to docker",
        await req("POST", "/jobs", {"task_id": str(tid), "agents": ["nop"]}),
    )
    APP.state.services = base
    DB.execute("delete from job_submissions where task_id=%s", (tid,))


asyncio.run(main())
