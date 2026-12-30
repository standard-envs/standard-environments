"""Storage and withdrawal of audience-specific Run scores answers."""

from pathlib import Path
from runpy import run_path
from uuid import uuid4

import sqlalchemy as sa
from sqlglot import exp, parse_one
from sqlglot.executor import execute

from ge_api.db.tables import Base
from ge_api.services.public_benchmark_round_inputs import _INPUTS

_VERSIONS = Path(__file__).parents[1] / "migrations/versions"
_MIGRATION = run_path(str(_VERSIONS / "20261230_authorized_benchmark_rounds.py"))


def test_benchmark_can_hold_independent_grants_without_locking_sources() -> None:
    """Each audience gets its own answer and the same proof fields as a public page."""
    tables = Base.metadata.tables
    assert "authorized_benchmark_rounds" in tables
    grants = tables["authorized_benchmark_rounds"]
    assert list(grants.primary_key.columns.keys()) == ["benchmark_id", "key"]
    assert not grants.foreign_keys
    assert isinstance(grants.c.priority.type, sa.SmallInteger)
    assert isinstance(grants.c.organization_id.type, sa.Uuid)
    assert {column.name for column in grants.c if column.nullable} == {
        "organization_id"
    }
    for column in tables["public_benchmark_rounds"].c:
        assert isinstance(grants.c[column.name].type, type(column.type))
    assert grants.c.page_version.server_default is not None


def _update(table: str) -> exp.Expr:
    """Read the transition comparison installed for this source."""
    ddl = next(
        sql
        for sql in _MIGRATION["_triggers"](restore=False)
        if f"FUNCTION pbr_{table}() RETURNS" in sql
    )
    return parse_one(
        ddl.split("TG_OP = 'UPDATE' THEN")[1].split(";")[0], read="postgres"
    )


def test_share_move_withdraws_both_benchmarks_and_their_dependents() -> None:
    """Changing Edit alone preserves access, moving the share changes both ends."""
    update = _update("custom_benchmark_shares")
    delta, edges = update.find(exp.Union), update.find(exp.Values)
    assert delta is not None and edges is not None
    old = {"benchmark_id": str(uuid4()), "user_id": "reader", "can_edit": False}
    edit = old | {"can_edit": True}
    moved = edit | {"benchmark_id": str(uuid4())}
    assert not execute(delta, tables={"removed": [old], "inserted": [edit]}).rows
    changed = execute(delta, tables={"removed": [old], "inserted": [moved]})
    pending = {
        (kind.this, dict(zip(changed.columns, row, strict=True))[column.name])
        for values in edges.expressions
        for kind, column in [values.expressions]
        for row in changed.rows
    }
    assert pending == {
        (kind, benchmark["benchmark_id"])
        for kind in ("direct", "benchmark")
        for benchmark in (old, moved)
    }


def test_access_changes_reach_existing_watches() -> None:
    """Compare the projected facts even if the user, task or organization stays put."""
    org, task = str(uuid4()), str(uuid4())
    cases: list[tuple[str, dict[str, object], dict[str, str]]] = [
        (
            "users",
            {"user_id": "owner", "role": "admin", "is_active": True},
            {"role": "contributor"},
        ),
        (
            "organizations",
            {"organization_id": org, "kind": "shared"},
            {"kind": "personal"},
        ),
        (
            "organization_members",
            {"organization_id": org, "user_id": "a"},
            {"user_id": "b"},
        ),
        ("task_shares", {"task_id": task, "user_id": "a"}, {"user_id": "b"}),
    ]
    for table, before, change in cases:
        delta = _update(table).find(exp.Union)
        assert delta is not None
        changed = execute(
            delta, tables={"removed": [before], "inserted": [before | change]}
        )
        assert len(changed.rows) == 2, table


def test_truncate_includes_an_authorized_only_page_and_both_deletes_use_targets() -> (
    None
):
    """Truncation must find even an audience grant without a surviving watch."""
    settle = next(_MIGRATION["_triggers"](restore=False))
    statement = parse_one(settle.split(";")[-4], read="postgres")
    known = statement.find(exp.Subquery)
    assert known is not None
    tables = {
        name: [{"benchmark_id": str(uuid4())}]
        for name in (
            "public_benchmark_rounds",
            "authorized_benchmark_rounds",
            "public_benchmark_round_watches",
            "public_benchmark_round_asks",
        )
    }
    assert set(execute(known.this, tables=tables).rows) == {
        (rows[0]["benchmark_id"],) for rows in tables.values()
    }
    deletes = {
        delete.this.name
        for delete in statement.find_all(exp.Delete)
        if delete.args.get("using")
        and delete.args["using"][0].name == "targets"
        and delete.args["where"].this
        == exp.column("benchmark_id", "r").eq(exp.column("benchmark_id", "t"))
    }
    assert deletes == {"public_benchmark_rounds", "authorized_benchmark_rounds"}


def test_downgrade_restores_public_definitions_and_removes_access_triggers() -> None:
    """The original revision owns the exact rollback definitions."""
    public = run_path(str(_VERSIONS / "20261230_public_benchmark_rounds.py"))
    restored = set(_MIGRATION["_triggers"](restore=True))
    assert public["_SETTLE"] + public["_WITHDRAW"] + public["_END"] in restored
    for table in (
        "users",
        "custom_benchmarks",
        "tasks",
        "run_groups",
        "job_submissions",
        "trials",
    ):
        assert (
            public["_capture"](table).replace(
                "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"
            )
            in restored
        )
    for table in (
        "custom_benchmark_shares",
        "task_shares",
        "organization_members",
        "organizations",
    ):
        assert f"DROP FUNCTION pbr_{table}()" in restored
        for event in ("insert", "update", "delete", "truncate"):
            assert f"DROP TRIGGER pbr_{event}_{table} ON {table}" in restored


def test_regrade_source_jobs_tasks_and_organizations_are_watched() -> None:
    """Evaluate the watch branches on a regrade with a separate source and task."""
    tree = parse_one(str(_INPUTS), read="postgres")
    queries = {cte.alias: cte.this for cte in tree.find_all(exp.CTE)}
    original, replacement, source, other = (str(uuid4()) for _ in range(4))
    trial = str(uuid4())
    jobs = [
        {
            "job_id": job,
            "task_id": str(uuid4()),
            "organization_id": str(uuid4()),
            "retry_of_trial_id": trial if job == replacement else None,
            "source_agent_job_id": source if job == replacement else None,
        }
        for job in (original, replacement, source, other)
    ]
    regrades = execute(
        queries["regrades"],
        tables={
            "sources": [{"trial_id": trial}],
            "job_submissions": jobs,
        },
    )
    watched = execute(
        queries["watched_jobs"],
        tables={
            "jobs": [{"job_id": original}],
            "regrades": regrades,
        },
    )
    assert set(watched.rows) == {(original,), (replacement,), (source,)}
    arms = list(queries["inputs"].find_all(exp.Select))
    tables = {"watched_jobs": watched, "job_submissions": jobs}
    named = next(
        arm
        for arm in queries["named"].find_all(exp.Select)
        if any(t.name == "job_submissions" for t in arm.find_all(exp.Table))
    )
    assert set(execute(named, tables=tables).rows) == {
        (job["task_id"],) for job in jobs[:3]
    }
    target, group, version = (str(uuid4()) for _ in range(3))
    group_id, version_id = str(uuid4()), str(uuid4())
    inputs = {
        **tables,
        "owner_account": [{"organization_id": target}],
        "related": [{"group_id": group_id}],
        "run_groups": [{"group_id": group_id, "organization_id": group}],
        "versions": [{"task_id": version_id}],
        "tasks": [{"task_id": version_id, "organization_id": version}],
    }
    edges = {
        row
        for arm in arms
        if arm.expressions[0].this in ("organization", "job")
        for row in execute(arm, tables=inputs).rows
    }
    assert edges == {
        *(("organization", org) for org in (target, group, version)),
        *(("organization", job["organization_id"]) for job in jobs[:3]),
        *(("job", job["job_id"]) for job in jobs[:3]),
    }


def test_direct_share_recipient_account_and_identities_revoke_rounds() -> None:
    """An identity deletion or deactivation must reach the recipient's benchmark."""
    target = str(uuid4())
    tree = parse_one(str(_INPUTS).replace(":benchmark", f"'{target}'"), read="postgres")
    queries = {cte.alias: cte.this for cte in tree.find_all(exp.CTE)}
    tables = {
        "owner_account": [{"owner_id": "owner", "organization_id": None}],
        "custom_benchmark_shares": [
            {"benchmark_id": target, "user_id": "reader"},
            {"benchmark_id": str(uuid4()), "user_id": "other"},
        ],
        "identities": [
            {"user_id": uid, "provider": "google", "subject": subject}
            for uid, subject in [
                ("owner", "one"),
                ("reader", "two"),
                ("other", "three"),
            ]
        ],
    }
    edges = set()
    for query in queries["inputs"].find_all(exp.Select):
        arm = query.copy()
        kind, source = arm.expressions
        if kind.this not in ("user", "identity"):
            continue
        # Project the inputs to the hashes before PostgreSQL converts them to UUIDs.
        arm.set("expressions", [kind, *source.find_all(exp.Column)])
        relation = arm.args["from_"].this.name
        if relation not in tables:
            arm.with_(relation, as_=queries[relation], copy=False)
        edges.update(execute(arm, tables=tables).rows)
    assert edges == {
        ("user", "owner"),
        ("user", "reader"),
        ("identity", "google", "one"),
        ("identity", "google", "two"),
    }
