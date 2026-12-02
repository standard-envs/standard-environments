"""A task push and its old version's grade use the same transaction lock order."""

import ast
import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _wait_locked
from custom_benchmark_rounds_api_support import OWNER, _group, _trial
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_api
from ge_api.db.tables import (
    AnalyzeModelStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.deps import get_session
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.services import private_versions, score_projection
from ge_api.services.bundles import archive_dir, ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role




def _callers(name: str) -> set[tuple[str, str]]:
    """Every (file under ge_api, function) whose body calls *name*."""
    root = Path(ge_api.__file__).parent
    found = set()
    for path in root.rglob("*.py"):
        for func in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(func):
                if isinstance(call, ast.Call) and name in (
                    getattr(call.func, "id", None),
                    getattr(call.func, "attr", None),
                ):
                    found.add((str(path.relative_to(root)), func.name))
    return found


def test_every_path_that_repoints_members_enters_a_sealed_boundary():
    """A new caller of the follow path must be given the boundary before it ships."""
    assert _callers("repoint_members") == {
        ("services/private_versions.py", "_follow"),
        ("services/fork_updates.py", "apply_prepared_update"),
    }
    assert _callers("_follow") == {
        ("services/private_versions.py", "follow_pushed_version"),
        ("services/private_versions.py", "save_private_version"),
    }
    assert {path for path, _ in _callers("follow_pushed_version")} == {
        "routers/bundles.py",
        "services/upload_sessions.py",
        "services/repo_imports.py",
    }
