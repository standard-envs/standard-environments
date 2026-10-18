"""Replay of POST /jobs refusals against the REAL ge_api app + local ge_test_rampup DB.

Caveat: `harbor_shim_probe` stands in for the private `harbor` fork (placeholder
classes) and for POSIX-only modules. Only branches that run before any Harbor
call are reachable; each result below is what the real handler returned.
"""

import asyncio
import json
import os
import uuid

os.environ["GE_API_DATABASE_URL"] = (
    "postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup_apipath"
)
os.environ["GE_API_ENV"] = "probe"
import harbor_shim_probe  # noqa: F401  (must precede ge_* imports)
import httpx

from ge_api.main import create_app
from ge_core.adapters.factory import build_services

APP = create_app()
APP.state.services = build_services()


async def call(label, body, user="dev-contributor", headers=None):
    """POST one body to /jobs as a dev user and print the status and reply."""
    h = {"X-Dev-User": user} if user else {}
    h.update(headers or {})
    transport = httpx.ASGITransport(app=APP, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/jobs", json=body, headers=h)
    try:
        detail = r.json()
    except Exception:
        detail = r.text
    print(
        f"[{r.status_code}] {label}\n      body   = {json.dumps(body)}\n"
        f"      reply  = {json.dumps(detail)[:420]}\n"
    )


async def seed():
    """One user and one Task row (no bundle in storage, no archive_digest)."""
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.db.tables import Task, User
    from ge_core.models.review import ReviewState
    from ge_core.ports.identity import Role

    eng = create_async_engine(os.environ["GE_API_DATABASE_URL"])
    async with async_sessionmaker(eng)() as s:
        if await s.get(User, "dev-contributor") is None:
            s.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
            await s.flush()
        from ge_core.models.task import TaskVisibility

        ids = []
        for name, archive in (
            ("probe-task", None),
            ("probe-task-archived", "sha256:" + "a" * 64),
        ):
            t = (await s.scalars(sa.select(Task).where(Task.name == name))).first()
            if t is None:
                t = Task(
                    org="probe",
                    name=name,
                    version=1,
                    digest="sha256:" + ("0" if archive is None else "1") * 64,
                    state=ReviewState.DRAFT,
                    contributor_id="dev-contributor",
                    title=name,
                    visibility=TaskVisibility.PRIVATE,
                    archive_digest=archive,
                )
                s.add(t)
                await s.flush()
            ids.append(str(t.task_id))
        await s.commit()
    await eng.dispose()
    return ids


async def main():
    """Run each POST /jobs refusal case in order, seeding two Tasks midway."""
    rid = str(uuid.uuid4())
    await call(
        "unknown dev principal", {"task_id": rid, "agents": ["nop"]}, user="nobody-here"
    )
    await call("empty body", {})
    await call(
        "both task_id and draft_id",
        {
            "task_id": rid,
            "draft_id": rid,
            "expected_revision_id": rid,
            "agents": ["nop"],
        },
    )
    await call("task but no agents/targets", {"task_id": rid})
    await call(
        "unknown field (extra=forbid)", {"task_id": rid, "agents": ["nop"], "bogus": 1}
    )
    await call("n_attempts=0", {"task_id": rid, "agents": ["nop"], "n_attempts": 0})
    await call(
        "targets + agents",
        {
            "task_id": rid,
            "agents": ["nop"],
            "targets": [{"harness": "goose", "provider_model_id": "x/y"}],
        },
    )
    await call("task that does not exist", {"task_id": rid, "agents": ["nop"]})
    tid, tid2 = await seed()
    print(
        f"--- seeded Task {tid} (private, owner dev-contributor, no archive_digest) ---"
    )
    print()
    await call(
        "gateway=litellm, not configured",
        {"task_id": tid, "agents": ["nop"], "gateway": "litellm"},
    )
    await call(
        "unknown skill_overlay_id",
        {"task_id": tid, "agents": ["nop"], "skill_overlay_id": rid},
    )
    await call(
        "unknown credential_id (archive_digest check fires first)",
        {"task_id": tid, "agents": ["nop"], "credential_id": rid},
    )
    await call(
        "someone else's PRIVATE task (dev-lab)",
        {"task_id": tid, "agents": ["nop"]},
        user="dev-lab",
    )
    await call("plain submit of the seeded task", {"task_id": tid, "agents": ["nop"]})
    print(f"--- second Task {tid2}: archive_digest set, but no bundle in storage ---")
    print()
    await call(
        "archive_digest set, bundle missing", {"task_id": tid2, "agents": ["nop"]}
    )
    await call(
        "same, but unknown credential_id",
        {"task_id": tid2, "agents": ["nop"], "credential_id": rid},
    )
    await call(
        "draft that does not exist",
        {"draft_id": rid, "expected_revision_id": rid, "agents": ["nop"]},
    )


asyncio.run(main())
