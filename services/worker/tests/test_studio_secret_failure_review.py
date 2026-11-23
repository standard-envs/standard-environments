"""A failed credential lookup must not abort every subsequent admission tick."""

from __future__ import annotations

import inspect
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_studio_lane_admission import _endpoint, _job

from ge_api.db.tables import JobSubmission, User
from ge_core.config import Settings
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.studio_admission import studio_admission_for_tick


class _FailingSecretStore:
    """Expose the RuntimeError that production KMS get raises on backend faults."""

    def __init__(self) -> None:
        """Count only real credential lookups made by endpoint target resolution."""
        self.calls = 0

    async def get(self, ref: str) -> str:
        """Fail the keyed endpoint before its status HTTP request can begin."""
        assert ref.startswith("kms:")
        self.calls += 1
        raise RuntimeError("KMS decrypt backend unavailable")


class _PublicResolver:
    """Resolve the public endpoint without depending on external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return an address accepted by the production SSRF check."""
        assert host == "studio.example.com"
        return ("1.1.1.1",)


class _UnreachedTransport:
    """A failed credential lookup must never reach status HTTP."""

    async def request(self, method: str, url: str, **kwargs):
        """Reject a request that would bypass the failed key resolution."""
        raise AssertionError(f"unexpected endpoint request: {method} {url}")


async def test_secret_store_failure_does_not_abort_successive_admission_ticks(
    isolated_engine,
) -> None:
    """Main aborts once then throttles; repeated failure must not starve a claim."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    alias = f"sh-{uuid4().hex[:8]}-secret-failure"
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await seed.flush()
        endpoint, _model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="keyed endpoint with unavailable vault",
            alias=alias,
            parallel_slots=2,
        )
        endpoint.upstream_key_secret_ref = "kms:" + "a" * 32
        related = _job(status=RunStatus.PENDING, alias=alias)
        unrelated = _job(
            status=RunStatus.PENDING,
            alias=f"sh-{uuid4().hex[:8]}-unrelated-secret-review",
        )
        seed.add_all([related, unrelated])
        await seed.commit()
        unrelated_id = unrelated.job_id

    secrets = _FailingSecretStore()
    settings = Settings(_env_file=None)
    legacy = "refresh_cache" in inspect.signature(studio_admission_for_tick).parameters
    refresh_cache = {}
    failures = []
    claimed_ids = []
    for tick in range(2):
        try:
            async with factory() as worker:
                await worker.execute(
                    sa.text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtext(current_database()), :key)"
                    ),
                    {"key": 0x474521},
                )
                options = {"refresh_cache": refresh_cache} if legacy else {}
                admission = await studio_admission_for_tick(
                    worker,
                    store=secrets,
                    settings=settings,
                    resolver=_PublicResolver(),
                    transport=_UnreachedTransport(),
                    **options,
                )
                claimed = await store.claim(
                    worker,
                    job_ids=[unrelated_id],
                    exclude_job_ids=admission.blocked_job_ids,
                )
                if claimed is not None:
                    claimed_ids.append(claimed.job_id)
                await worker.commit()
        except RuntimeError as exc:
            assert str(exc) == "KMS decrypt backend unavailable"
            failures.append(tick)

    print(f"legacy={legacy} failed_ticks={failures} secret_gets={secrets.calls}")
    if legacy:
        assert failures == [0], "main must fail once, then skip its cached failure"
    assert 1 not in failures, "the same credential failure aborted the second tick"
    assert claimed_ids == [unrelated_id]
    assert secrets.calls == 1
    async with factory() as reader:
        unrelated = await reader.get(JobSubmission, unrelated_id)
        assert unrelated is not None and unrelated.status is RunStatus.RUNNING
