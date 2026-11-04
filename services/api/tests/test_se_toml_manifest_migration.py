"""Stored manifest paths move from `ge.toml` names to `se.toml` ones and back."""

from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session
from test_migrations import _alembic_config

from ge_api.db.tables import (
    CustomBenchmark,
    RepoBenchmark,
    RepoImport,
    RepoSource,
    SkillOverlay,
    SkillRefinement,
    TaskQaSession,
    User,
)
from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Role

BEFORE = "e36188757ba4"
#: Production's shapes (2026-11-04): a root default, nested set paths, and a
#: named manifest; `evals.toml` is no manifest name and must not move.
GE_PATHS = {
    "root": "ge.toml",
    "named": "config/ge.article.toml",
    "other": "evals.toml",
}
SET_PATH = "packages/plugins/code-review/ge.toml"


def _paths(engine: sa.Engine) -> tuple[list[str], list[str], list[str]]:
    """Each table's stored manifest paths, sorted."""
    with engine.connect() as conn:
        return tuple(  # type: ignore[return-value]
            sorted(conn.scalars(sa.text(f"SELECT manifest_path FROM {table}")).all())
            for table in ("repo_sources", "repo_imports", "repo_benchmarks")
        )


def _snapshot_paths(engine: sa.Engine) -> tuple[str, list[str | None]]:
    """The refinement's snapshot path and each feedback item's snapshot path."""
    with engine.connect() as conn:
        target, feedback = conn.execute(
            sa.text("SELECT target, feedback FROM skill_refinements")
        ).one()
    items = [item.get("prompt_snapshot", {}).get("manifest_path") for item in feedback]
    return target["prompt_snapshot"]["manifest_path"], items


def test_manifest_paths_move_to_se_and_back(database_url):
    """Every set keeps its key under the new name; the downgrade restores the old."""
    with temporary_migrated_database(database_url, purpose="se-toml") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            command.downgrade(config, BEFORE)
            with Session(engine) as session:
                user = User(user_id=str(uuid4()), role=Role.ADMIN)
                session.add(user)
                session.flush()
                sources = {
                    key: RepoSource(
                        owner_id=user.user_id,
                        installation_id=1,
                        github_repo_id=number,
                        github_user_id=3,
                        full_name=f"davidbzyk/repo-{number}",
                        default_branch="main",
                        manifest_path=path,
                    )
                    for number, (key, path) in enumerate(GE_PATHS.items(), start=1)
                }
                session.add_all(sources.values())
                session.flush()
                root = sources["root"].source_id
                session.add(
                    RepoImport(
                        source_id=root,
                        manifest_path=SET_PATH,
                        commit_sha="a" * 40,
                        state="done",
                    )
                )
                benchmark = CustomBenchmark(
                    owner_id=user.user_id,
                    name="Code review",
                    domain_keys=[],
                    capability_keys=[],
                    environment_keys=[],
                    taxonomy_version="v1",
                )
                session.add(benchmark)
                session.flush()
                session.add(
                    RepoBenchmark(
                        benchmark_id=benchmark.benchmark_id,
                        source_id=root,
                        manifest_path=SET_PATH,
                    )
                )
                # Production (2026-11-04): proposed refinements freeze the import's path
                # in target.prompt_snapshot and in their apply_draft receipts.
                qa = TaskQaSession(
                    owner_id=user.user_id,
                    plugin="code-review",
                    plugin_version="0.1.0",
                    model="gpt-6-luna",
                )
                overlay = SkillOverlay(
                    owner_id=user.user_id,
                    manifest_digest="sha256:" + "c" * 64,
                    folders=["code-review"],
                    file_count=1,
                    unpacked_bytes=1,
                )
                session.add_all([qa, overlay])
                session.flush()
                snapshot = {"commit": "a" * 40, "manifest_path": SET_PATH}
                session.add(
                    SkillRefinement(
                        session_id=qa.session_id,
                        request_id=uuid4(),
                        target={"prompt_snapshot": snapshot, "prompt_workspace": True},
                        context={},
                        objective="Tighten the review",
                        base_overlay_id=overlay.overlay_id,
                        feedback=[
                            {"decision": "apply_draft", "prompt_snapshot": snapshot},
                            {"decision": "comment", "text": "keep ge.toml here"},
                        ],
                        status="proposed",
                    )
                )
                session.commit()

            command.upgrade(config, "head")
            se_set = "packages/plugins/code-review/se.toml"
            assert _paths(engine) == (
                ["config/se.article.toml", "evals.toml", "se.toml"],
                [se_set],
                [se_set],
            )
            with engine.connect() as conn:
                default = conn.scalar(
                    sa.text(
                        "SELECT column_default FROM information_schema.columns "
                        "WHERE table_name = 'repo_sources' "
                        "AND column_name = 'manifest_path'"
                    )
                )
            assert default is not None and "'se.toml'" in default
            assert _snapshot_paths(engine) == (se_set, [se_set, None])

            command.downgrade(config, BEFORE)
            assert _paths(engine) == (
                sorted(GE_PATHS.values()),
                [SET_PATH],
                [SET_PATH],
            )
            assert _snapshot_paths(engine) == (SET_PATH, [SET_PATH, None])
            command.upgrade(config, "head")
            command.check(config)
        finally:
            engine.dispose()
