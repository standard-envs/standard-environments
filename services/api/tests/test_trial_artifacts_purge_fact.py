"""`locate_trial_artifacts`: the purge fact it hands on, and the slim job it loads."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path, PurePath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import make_transient_to_detached, raiseload
from sqlalchemy.orm.attributes import set_committed_value

import ge_api.services.job_logs as job_logs
import ge_api.services.trial_artifacts as ta
from ge_api.db.tables import JobSubmission
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    locate_trial_artifacts,
    resolve_trial_artifacts,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import put_run_tree
from ge_core.ports.identity import Principal, Role

DIGEST = "sha256:" + "a" * 64


def _job(tmp_path, *, purged: bool, projection: bool = False) -> Any:
    """A job row as locate reads it: output dir, config, environment, purge mark."""
    config = (
        {
            "_cli_evidence_projection": {
                "policy": "numeric-grading-v1",
                "private_snapshot_digest": DIGEST,
            }
        }
        if projection
        else {}
    )
    return SimpleNamespace(
        job_id=uuid4(),
        output_dir=str(tmp_path),
        harbor_job_config=config,
        environment="docker",
        purged_at="2026-12-13" if purged else None,
    )


def _locate(job: Any, **overrides: Any):
    """Run locate for a trial of *job* with a mocked session."""
    trial = SimpleNamespace(
        trial_id=uuid4(), job_id=job.job_id, trial_name="trial-1", agent_name="codex"
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=job),
        scalar=AsyncMock(return_value=False),
        close=AsyncMock(),
    )
    return locate_trial_artifacts(session, trial, **overrides)  # type: ignore[arg-type]


def _resolved() -> ResolvedTrialArtifacts:
    """A tree that has not been told anything about purging."""
    return ResolvedTrialArtifacts(uuid4(), PurePath("t"), PurePath("j"), "codex")


@pytest.mark.asyncio
@pytest.mark.parametrize("purged", [True, False])
async def test_the_job_output_tree_carries_the_jobs_purge_fact(
    tmp_path, purged
) -> None:
    """A purged job's local-path tree still resolves, and says it is purged."""
    (tmp_path / "trial-1").mkdir()
    located = await _locate(_job(tmp_path, purged=purged))
    assert located is not None
    assert located.purged is purged


@pytest.mark.asyncio
@pytest.mark.parametrize("purged", [True, False])
async def test_the_agent_phase_tree_carries_the_jobs_purge_fact(
    tmp_path, monkeypatch, purged
) -> None:
    """The regraded agent-phase variant is marked from the same job row."""
    monkeypatch.setattr(
        ta, "_agent_phase_rows", AsyncMock(return_value=("trial-0", []))
    )
    monkeypatch.setattr(ta, "resolve_job_trial", AsyncMock(return_value=_resolved()))
    located = await _locate(_job(tmp_path, purged=purged), phase=ta.AGENT_PHASE)
    assert located is not None
    assert located.purged is purged


@pytest.mark.asyncio
async def test_a_retained_cli_original_is_marked_unpurged(
    tmp_path, monkeypatch
) -> None:
    """A CLI original opened directly, past its own purge check, is marked too."""
    storage = SimpleNamespace(exists=AsyncMock(return_value=True))
    opened = AsyncMock(return_value=_resolved())
    fallback = AsyncMock(return_value=None)
    monkeypatch.setattr(ta, "open_job_trial", opened)
    monkeypatch.setattr(ta, "resolve_job_trial", fallback)
    located = await _locate(
        _job(tmp_path, purged=False, projection=True), storage=storage
    )
    assert located is not None
    assert located.purged is False
    opened.assert_awaited_once()
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_purged_cli_original_still_resolves_nothing(
    tmp_path, monkeypatch
) -> None:
    """The CLI branch's own purge answer is unchanged by the carried fact."""
    storage = SimpleNamespace(exists=AsyncMock(return_value=True))
    opened = AsyncMock(return_value=_resolved())
    monkeypatch.setattr(ta, "open_job_trial", opened)
    located = await _locate(
        _job(tmp_path, purged=True, projection=True), storage=storage
    )
    assert located is None
    opened.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_purge_fact_is_read_before_the_tree_is_opened(
    tmp_path, monkeypatch
) -> None:
    """A job that no longer answers once the session closes still marks the tree."""
    job = _job(tmp_path, purged=True)

    async def resolve(*_args: Any, **_kwargs: Any) -> ResolvedTrialArtifacts:
        """Open the tree after the job's loaded state has gone."""
        job.purged_at = None
        return _resolved()

    monkeypatch.setattr(ta, "resolve_job_trial", resolve)
    located = await _locate(job)
    assert located is not None
    assert located.purged is True


SIDE_TABLES = tuple(sa.inspect(JobSubmission).relationships.keys())


def _row(columns: dict[str, Any], *, slim: bool) -> JobSubmission:
    """A loaded job row; reading a side table of a *slim* one raises."""
    job = JobSubmission(**columns)
    make_transient_to_detached(job)
    if not slim:
        for name in SIDE_TABLES:
            many = sa.inspect(JobSubmission).relationships[name].uselist
            set_committed_value(job, name, [] if many else None)
    return job


class _JobSession:
    """A session over one job: each load is noted, with side tables unless refused."""

    def __init__(
        self,
        columns: dict[str, Any],
        *,
        phases: Iterable[tuple[str, str]] = (),
        trial: Any = None,
        held: JobSubmission | None = None,
    ) -> None:
        """Serve *columns* as the job, *phases* and *trial* as its other rows."""
        self.columns, self.phases = columns, list(phases)
        self.trial, self.held = trial, held
        self.loads: list[str] = []

    async def get(
        self, model: Any, key: Any, *, populate_existing: bool = False, options=()
    ) -> JobSubmission:
        """The held row as it is, else a new one loaded as *options* ask."""
        assert (model, key) == (JobSubmission, self.columns["job_id"])
        if self.held is not None and not populate_existing:
            return self.held
        refuse: Any = raiseload("*")
        slim = [option.strategy for option in options] == [refuse.strategy]
        self.loads.append("slim" if slim else "full")
        return _row(self.columns, slim=slim)

    async def scalar(self, query: Any) -> Any:
        """The authorized trial, or False for persisted `trial_team_members` checks."""
        if "trial_team_members" in str(query):
            return False
        return self.trial

    async def execute(self, _query: Any) -> Any:
        """The job's phase rows, or empty plugin gateway rows."""
        return SimpleNamespace(tuples=lambda: self.phases, all=lambda: [])

    async def close(self) -> None:
        """Give the connection back."""


def _columns(output_dir: Path, **overrides: Any) -> dict[str, Any]:
    """The columns of a finished remote job, as the finder reads them."""
    return {
        "job_id": uuid4(),
        "output_dir": str(output_dir),
        "harbor_job_config": {},
        "environment": "gcpbatch",
        "external_ref": None,
        "purged_at": None,
        "submitted_by": "u",
        "source_agent_job_id": None,
        "log_redaction_by_pattern": True,
    } | overrides


async def _found(tmp_path: Path, way: str) -> tuple[_JobSession, Any]:
    """Locate a trial whose files are kept *way*; the session and what was found."""
    storage = LocalFileStorage(tmp_path / "store")
    columns = _columns(tmp_path / "gone")
    job_id = columns["job_id"]
    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="trial-1",
        agent_name="codex",
        harbor_payload={"config": {"source_trial": {"path": "jobs/x/trial-0"}}},
    )
    folder = "trial-0" if way == "agent" else "trial-1"
    root = tmp_path / "run"
    output = root if way == "cli" else root / "jobs" / str(job_id)
    (output / folder).mkdir(parents=True)
    (output / folder / "result.json").write_text("{}")
    phases: list[tuple[str, str]] = []
    overrides: dict[str, Any] = {}
    if way == "host":
        columns |= {"output_dir": str(output), "environment": "docker"}
    else:
        digest = (await put_run_tree(storage, root)).digest
        overrides["storage"] = storage
        if way == "cli":
            columns["harbor_job_config"] = {
                "_cli_evidence_projection": {
                    "policy": "numeric-grading-v1",
                    "private_snapshot_digest": digest,
                }
            }
        else:
            phases = [("agent" if way == "agent" else "grader", digest)]
            overrides["lane_output_storage"] = AsyncMock(return_value=storage)
        if way == "agent":
            overrides["phase"] = ta.AGENT_PHASE
    session = _JobSession(columns, phases=phases)
    return session, await locate_trial_artifacts(session, trial, **overrides)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("way", "folder"),
    [
        ("host", "trial-1"),
        ("stored", "trial-1"),
        ("agent", "trial-0"),
        ("cli", "trial-1"),
    ],
)
async def test_every_way_of_finding_files_needs_no_side_table(
    tmp_path, way, folder
) -> None:
    """Files are found from a job whose side tables are unloaded and raise if read."""
    session, found = await _found(tmp_path, way)
    assert session.loads == ["slim"]
    assert found is not None and found.trial_dir.name == folder
    assert ta.trial_present(found)
    assert (found.tree is None) is (way == "host")


def _on_host(tmp_path: Path, *, held: bool = False) -> _JobSession:
    """A session whose authorized trial has its files on this host; *held* has its
    whole job loaded already."""
    output = tmp_path / "jobs" / "j"
    (output / "trial-1").mkdir(parents=True)
    columns = _columns(output, environment="docker")
    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=columns["job_id"],
        trial_name="trial-1",
        agent_name="codex",
    )
    whole = _row(columns, slim=False) if held else None
    return _JobSession(columns, trial=trial, held=whole)


@pytest.mark.asyncio
async def test_a_masked_read_loads_only_scrubber_side_tables_once(
    tmp_path, monkeypatch
) -> None:
    """A masked read loads the job once with only `gateway_route` and `credentials`."""
    session = _on_host(tmp_path)
    session.columns["log_redaction_by_pattern"] = False
    events: list[str] = []
    orig_close = session.close

    async def tracked_close() -> None:
        """Record when the DB session is released."""
        events.append("close")
        await orig_close()

    session.close = tracked_close  # type: ignore[assignment]
    scrubber_keys = {"gateway_route", "credentials"}
    seen_options: list[tuple[Any, ...]] = []
    orig_get = session.get

    async def tracked_get(
        model: Any, key: Any, *, populate_existing: bool = False, options=()
    ) -> JobSubmission:
        """Capture load options and serve a job whose unused side tables raise."""
        seen_options.append(tuple(options))
        if options and len(options) > 1:
            job = JobSubmission(**session.columns)
            make_transient_to_detached(job)
            for name in scrubber_keys:
                many = sa.inspect(JobSubmission).relationships[name].uselist
                set_committed_value(job, name, [] if many else None)
            session.loads.append("scrubber")
            return job
        return await orig_get(
            model, key, populate_existing=populate_existing, options=options
        )

    session.get = tracked_get  # type: ignore[assignment]

    async def fake_vault(ref: str) -> str:
        """Verify the DB connection closed before any vault call runs."""
        events.append(f"vault:{ref}")
        return "a-made-up-key-0123456789"

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=["cap-1"])
    )

    async def read_caps(_s: Any, _r: Any) -> list[str]:
        """Read one capture blob through `fake_vault`."""
        return [await fake_vault("cap-1")]

    monkeypatch.setattr(job_logs, "read_job_log_redaction_materials", read_caps)
    found = await resolve_trial_artifacts(
        session,  # type: ignore[arg-type]
        Principal(user_id="u", role=Role.ADMIN),
        session.trial.trial_id,
        secrets=SimpleNamespace(get=fake_vault),
    )
    assert session.loads == ["scrubber"]
    assert found is not None
    assert len(seen_options) == 1 and seen_options[0] == job_logs.SCRUBBER_JOB_OPTIONS
    assert events.index("close") < events.index("vault:cap-1")


@pytest.mark.asyncio
async def test_resolve_trial_artifacts_reuses_trial_and_queries_agent_phases_once(
    tmp_path,
) -> None:
    """Passing `trial` skips re-querying Trial; `phase=agent` reads phases once."""
    storage = LocalFileStorage(tmp_path / "store")
    columns = _columns(tmp_path / "gone")
    job_id = columns["job_id"]
    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="trial-1",
        agent_name="codex",
        submitted_by="u",
        harbor_payload={"config": {"source_trial": {"path": "jobs/x/trial-0"}}},
    )
    root = tmp_path / "run"
    (root / "jobs" / str(job_id) / "trial-0").mkdir(parents=True)
    (root / "jobs" / str(job_id) / "trial-0" / "result.json").write_text("{}")
    digest = (await put_run_tree(storage, root)).digest
    session = _JobSession(columns, phases=[("agent", digest)], trial=trial)

    async def no_trial_requery(query: Any) -> Any:
        """Refuse any re-query of `trials` while answering team-member checks False."""
        if "trial_team_members" in str(query):
            return False
        raise AssertionError("Trial re-queried")

    session.scalar = AsyncMock(side_effect=no_trial_requery)  # type: ignore[assignment]
    phase_queries = 0
    orig_execute = session.execute

    async def count_phases(query: Any) -> Any:
        """Count JobProviderPhase SELECT queries."""
        nonlocal phase_queries
        phase_queries += 1
        return await orig_execute(query)

    session.execute = count_phases  # type: ignore[assignment]
    found = await resolve_trial_artifacts(
        session,  # type: ignore[arg-type]
        Principal(user_id="u", role=Role.ADMIN),
        trial.trial_id,
        trial=trial,  # type: ignore[arg-type]
        storage=storage,
        lane_output_storage=AsyncMock(return_value=storage),
        secrets=None,
        phase=ta.AGENT_PHASE,
    )
    assert found is not None and found.trial_dir.name == "trial-0"
    assert phase_queries == 1


@pytest.mark.asyncio
async def test_an_unmasked_read_loads_the_job_once(tmp_path) -> None:
    """A read without the vault loads no side table, and still masks by shape."""
    session = _on_host(tmp_path)
    found = await resolve_trial_artifacts(
        session,  # type: ignore[arg-type]
        Principal(user_id="u", role=Role.ADMIN),
        session.trial.trial_id,
        secrets=None,
    )
    assert session.loads == ["slim"]
    assert found is not None and found.scrubber is ta.scrub


@pytest.mark.asyncio
async def test_a_caller_that_holds_the_whole_job_keeps_it(tmp_path) -> None:
    """The finder uses a job the session already holds and never loads over it."""
    session = _on_host(tmp_path, held=True)
    assert await locate_trial_artifacts(session, session.trial) is not None  # type: ignore[arg-type]
    assert session.loads == []
