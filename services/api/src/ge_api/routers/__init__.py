"""HTTP routers, one per SPEC 7 service.

health    liveness, readiness, whoami
bundles   ingest -> store by digest -> index -> validity gate
tasks     search, detail, version history (the index, read side)
trials    Harbor's results, read side (category A)
review    the fixed pipeline
catalog   app catalog + component registry
"""

from ge_api.routers import bundles, catalog, health, review, tasks, trials

__all__ = ["bundles", "catalog", "health", "review", "tasks", "trials"]
