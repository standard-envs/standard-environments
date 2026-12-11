"""HTTP routers, one per SPEC 7 service.

health    liveness, readiness, whoami
bundles   ingest -> store by digest -> index -> validity gate
jobs      submit a Harbor run against a stored task, and poll it
tasks     search, detail, version history (the index, read side)
trials    Harbor's results, read side (category A)
review    the fixed pipeline
catalog   app catalog + component registry
settings  the per-user credential vault (SPEC 5.3c, 8.4j)
"""

from __future__ import annotations

from types import ModuleType
from typing import TYPE_CHECKING

__all__ = [
    "agents",
    "bundles",
    "catalog",
    "diagnostics",
    "health",
    "jobs",
    "review",
    "run_groups",
    "settings",
    "tasks",
    "trials",
]

if TYPE_CHECKING:
    from ge_api.routers import (
        agents,
        bundles,
        catalog,
        diagnostics,
        health,
        jobs,
        review,
        run_groups,
        settings,
        tasks,
        trials,
    )


def __getattr__(name: str) -> ModuleType:
    """Load exported router modules on first attribute access."""
    # Review (local), shown invalid: dynamic import_module(f"...") trips
    # test_workspace_errors.py's UNRESOLVED_DYNAMIC_IMPORT guard on ge_api.routers.
    match name:
        case "agents":
            import ge_api.routers.agents as agents

            return agents
        case "bundles":
            import ge_api.routers.bundles as bundles

            return bundles
        case "catalog":
            import ge_api.routers.catalog as catalog

            return catalog
        case "diagnostics":
            import ge_api.routers.diagnostics as diagnostics

            return diagnostics
        case "health":
            import ge_api.routers.health as health

            return health
        case "jobs":
            import ge_api.routers.jobs as jobs

            return jobs
        case "review":
            import ge_api.routers.review as review

            return review
        case "run_groups":
            import ge_api.routers.run_groups as run_groups

            return run_groups
        case "settings":
            import ge_api.routers.settings as settings

            return settings
        case "tasks":
            import ge_api.routers.tasks as tasks

            return tasks
        case "trials":
            import ge_api.routers.trials as trials

            return trials
        case _:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Expose exported router names to introspection."""
    return sorted(__all__)
