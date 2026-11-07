"""Downgrades cannot discard retained private-skill execution identities."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session
from test_migrations import _alembic_config

from ge_api.db.schema_revision import alembic_head
from ge_api.db.tables import Analysis, SkillOverlay, User
from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Role


def test_refinement_downgrade_preserves_ordinary_override_analysis(database_url):
    """An ordinary report outlives its source revision without losing executed bytes."""
    with temporary_migrated_database(
        database_url, purpose="refinement-identity"
    ) as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with Session(engine) as session:
                user = User(user_id=str(uuid4()), role=Role.ADMIN)
                session.add(user)
                session.flush()
                overlay = SkillOverlay(
                    owner_id=user.user_id,
                    manifest_digest="sha256:" + "a" * 64,
                    folders=["analysis"],
                    file_count=1,
                    unpacked_bytes=1,
                )
                session.add(overlay)
                session.flush()
                report = Analysis(
                    target_kind="jobs",
                    producer="run-analysis@0.1.0",
                    status="ready",
                    manifest_digest="sha256:" + "b" * 64,
                    file_count=1,
                    unpacked_bytes=1,
                    skill_overlay_id=overlay.overlay_id,
                )
                session.add(report)
                session.commit()
                report_id, overlay_id = report.analysis_id, overlay.overlay_id
            with engine.connect() as conn:
                assert (
                    conn.scalar(sa.text("SELECT count(*) FROM skill_refinements")) == 0
                )
            with pytest.raises(RuntimeError, match="require the refinement schema"):
                command.downgrade(config, "5e7a1c2d9b40")
            with engine.begin() as conn:
                assert (
                    conn.scalar(
                        sa.text(
                            "SELECT skill_overlay_id FROM analyses "
                            "WHERE analysis_id=:id"
                        ),
                        {"id": report_id},
                    )
                    == overlay_id
                )
                # The refused downgrade rolls back whole: the schema stays at head.
                assert (
                    conn.scalar(sa.text("SELECT version_num FROM alembic_version"))
                    == alembic_head()
                )
                conn.execute(
                    sa.text("DELETE FROM analyses WHERE analysis_id=:id"),
                    {"id": report_id},
                )
            command.downgrade(config, "5e7a1c2d9b40")
            command.upgrade(config, "head")
            command.check(config)
        finally:
            engine.dispose()


@pytest.mark.parametrize("kind", ["overlay", "trial", "analysis", "job", "derived_job"])
def test_private_evidence_blocks_downgrade_after_lineage_deletion(database_url, kind):
    """Durable private artifacts cannot lose their owner-only flag on downgrade."""
    from ge_api.db.tables import JobSubmission, Trial
    from ge_core.models.market import CredentialSource

    with temporary_migrated_database(database_url, purpose="private-evidence") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with Session(engine) as session:
                user = User(user_id=str(uuid4()), role=Role.ADMIN)
                session.add(user)
                session.flush()
                if kind == "overlay":
                    row = SkillOverlay(
                        owner_id=user.user_id,
                        owner_only=True,
                        manifest_digest="sha256:" + "a" * 64,
                        folders=["private"],
                        file_count=1,
                        unpacked_bytes=1,
                    )
                elif kind == "trial":
                    row = Trial(
                        trial_id=uuid4(),
                        trial_name="private",
                        task_name="private",
                        agent_name="nop",
                        credential_source=CredentialSource.UNKNOWN,
                        submitted_by=user.user_id,
                        owner_only=True,
                    )
                elif kind in {"job", "derived_job"}:
                    row = JobSubmission(
                        submitted_by=user.user_id,
                        harbor_job_config={"skill_overlay": {"owner_only": True}}
                        if kind == "job"
                        else {"owner_only": True},
                    )
                else:
                    row = Analysis(
                        target_kind="jobs",
                        producer="run-analysis@1",
                        status="failed",
                        submitted_by=user.user_id,
                        owner_only=True,
                    )
                session.add(row)
                session.commit()
                with pytest.raises(RuntimeError, match="require the refinement schema"):
                    command.downgrade(config, "5e7a1c2d9b40")
                session.refresh(row)
                assert (
                    row.harbor_job_config.get("owner_only")
                    or row.harbor_job_config.get("skill_overlay", {}).get("owner_only")
                    if kind in {"job", "derived_job"}
                    else row.owner_only
                )
                session.delete(row)
                session.commit()
            command.downgrade(config, "5e7a1c2d9b40")
            command.upgrade(config, "head")
            command.check(config)
        finally:
            engine.dispose()


def test_benchmark_purge_fence_survives_upgrade_and_blocks_downgrade(database_url):
    """An interrupted purge cannot lose its durable admission fence on downgrade."""
    from ge_api.db.tables import CustomBenchmark

    with temporary_migrated_database(database_url, purpose="purge-fence") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with Session(engine) as session:
                user = User(user_id=str(uuid4()), role=Role.ADMIN)
                session.add(user)
                session.flush()
                benchmark = CustomBenchmark(
                    owner_id=user.user_id,
                    name="preexisting",
                    domain_keys=[],
                    capability_keys=[],
                    taxonomy_version="1",
                )
                session.add(benchmark)
                session.commit()
                benchmark_id = benchmark.benchmark_id
            command.downgrade(config, "5e7a1c2d9b40")
            command.upgrade(config, "head")
            with engine.begin() as conn:
                assert (
                    conn.scalar(
                        sa.text(
                            "SELECT deletion_started_at FROM custom_benchmarks "
                            "WHERE benchmark_id=:id"
                        ),
                        {"id": benchmark_id},
                    )
                    is None
                )
                conn.execute(
                    sa.text(
                        "UPDATE custom_benchmarks SET deletion_started_at=now() "
                        "WHERE benchmark_id=:id"
                    ),
                    {"id": benchmark_id},
                )
            with pytest.raises(RuntimeError, match="require the refinement schema"):
                command.downgrade(config, "5e7a1c2d9b40")
            with engine.begin() as conn:
                assert (
                    conn.scalar(
                        sa.text(
                            "SELECT deletion_started_at FROM custom_benchmarks "
                            "WHERE benchmark_id=:id"
                        ),
                        {"id": benchmark_id},
                    )
                    is not None
                )
                conn.execute(
                    sa.text("DELETE FROM custom_benchmarks WHERE benchmark_id=:id"),
                    {"id": benchmark_id},
                )
            command.downgrade(config, "5e7a1c2d9b40")
            command.upgrade(config, "head")
            command.check(config)
        finally:
            engine.dispose()
