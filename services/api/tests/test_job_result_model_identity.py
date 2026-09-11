from uuid import uuid4

from ge_api.db.tables import Job, JobSubmission
from ge_api.services.results import ingest_job_result


async def test_job_result_rewrites_transient_model_alias_before_persistence(
    session,
) -> None:
    job_id = uuid4()
    alias = f"ge-ci-{job_id.hex}"
    canonical = "cheaperinference/gpt-4.1-nano"
    session.add(JobSubmission(job_id=job_id, harbor_job_config={}))
    await session.flush()

    await ingest_job_result(
        session,
        job_id,
        {
            "id": str(uuid4()),
            "n_total_trials": 0,
            "model": alias,
            "stats": {"evals": {alias: {"model": alias}}},
        },
        canonical_model_name=canonical,
        transient_model_alias=alias,
    )

    job = await session.get(Job, job_id)
    assert job is not None
    assert job.harbor_payload["model"] == canonical
    assert job.harbor_payload["stats"]["evals"] == {canonical: {"model": canonical}}
