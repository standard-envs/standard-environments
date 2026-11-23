"""The migration that gives an owner back the failure text a retry below another user's
replacement stored cut (`20261122_restore_owner_failure_messages.py`)."""

from __future__ import annotations

import copy
import importlib.util
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import Session
from test_migrations import _alembic_config
from test_replacement_failure_messages_migration import (
    REFUSAL,
    TEXT,
    _job,
    _messages,
    _stored,
)

from ge_api.db.tables import Trial, User
from ge_api.testing import temporary_migrated_database
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, VERIFIER_NOT_SCORED
from ge_core.ports.identity import Role

BEFORE = "ab03d24e8f51"
CUT = "AgentSafetyRefusalError"
_PATH = (
    Path(__file__).parents[1]
    / "migrations"
    / "versions"
    / "20261122_restore_owner_failure_messages.py"
)


def _migration():
    """The migration module, loaded from its file as Alembic loads it."""
    spec = importlib.util.spec_from_file_location("restore_owner_messages", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed(engine) -> tuple[dict[str, UUID], dict[str, object]]:
    """Store A's runs, B's cut replacements of them and retries of those, each marked;
    returns the ids by name and what each text must end as."""
    ids: dict[str, UUID] = {}
    with Session(engine) as session:
        for name in ("a", "b"):
            session.add(User(user_id=name, role=Role.CONTRIBUTOR, display_name=name))
        session.flush()
        source_job = _job(session, "a")
        ids["source"] = _stored(session, source_job, "a")
        ids["middle"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["source"]),
            "b",
            text=None,
        )
        # A's own retry of B's replacement of A's failed run: the bug's row.
        ids["back"] = _stored(
            session,
            _job(session, "a", retry_of_trial_id=ids["middle"]),
            "a",
            text=None,
        )
        # B's retry of B's replacement stays cut: B never ran the agent.
        ids["other"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["middle"]),
            "b",
            text=None,
        )
        # A refusal keeps its type name when cut, and the text returns whole.
        refusal = _stored(session, _job(session, "a"), "a", text=REFUSAL)
        graded = _stored(
            session, _job(session, "b", retry_of_trial_id=refusal), "b", text=CUT
        )
        ids["graded_back"] = _stored(
            session, _job(session, "a", retry_of_trial_id=graded), "a", text=CUT
        )
        # A cut copy of a counted type keeps its name, so a retry with no text at all
        # holds a failure of its own and takes none of the root's.
        ids["graded_bare"] = _stored(
            session, _job(session, "a", retry_of_trial_id=graded), "a", text=None
        )
        # A different code is another failure, so the root's text is not its text.
        other_code = _stored(session, _job(session, "a"), "a", code="agent_timeout")
        ids["code_root"] = other_code
        ids["code"] = _stored(
            session,
            _job(session, "a", retry_of_trial_id=other_code),
            "a",
            text=None,
        )
        # Another retryable flag, or a verifier failure, is another failure, as `uncut`
        # compares the whole failure, so the root's text is not its text.
        ids["flag"] = _stored(
            session,
            _job(session, "a", retry_of_trial_id=ids["middle"]),
            "a",
            text=None,
            retryable=True,
        )
        # Review finding shown invalid: a verifier row never holds an agent code, so a
        # row that differs from its root in phase alone is a shape no writer stores.
        ids["phase"] = _stored(
            session,
            _job(session, "a", retry_of_trial_id=ids["middle"]),
            "a",
            phase="verifier",
            code=VERIFIER_NOT_SCORED,
            text=None,
        )
        # B's replacement failed on its own text: A's retry of it holds a cut copy of
        # that failure, so A's root text is not its text.
        ids["distinct_mid"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["source"]),
            "b",
            text="ValueError: B's own",
        )
        ids["distinct_back"] = _stored(
            session,
            _job(session, "a", retry_of_trial_id=ids["distinct_mid"]),
            "a",
            text=None,
        )
        # A verifier failure is no agent failure, so B's retry of one holds the root's
        # cut copy and A's retry of that gets the text back.
        ids["verifier_mid"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["source"]),
            "b",
            phase="verifier",
            code=VERIFIER_NOT_SCORED,
            text="grader crashed",
        )
        ids["verifier_cut"] = _stored(
            session,
            _job(session, "b", retry_of_trial_id=ids["verifier_mid"]),
            "b",
            text=None,
        )
        ids["verifier_back"] = _stored(
            session,
            _job(session, "a", retry_of_trial_id=ids["verifier_cut"]),
            "a",
            text=None,
        )
        # A row with a text of its own is not a cut copy.
        ids["own"] = _stored(
            session,
            _job(session, "a", retry_of_trial_id=ids["middle"]),
            "a",
            text="ValueError: its own",
        )
        # A source job's agent trial is named by no chain, so such a row stays as is.
        ids["job_back"] = _stored(
            session, _job(session, "a", source_agent_job_id=source_job), "a", text=None
        )
        session.commit()
    ids["refusal"] = refusal
    ids["graded"] = graded
    with Session(engine) as session:
        for trial_id in ids.values():
            session.execute(
                sa.update(Trial)
                .where(Trial.trial_id == trial_id)
                .values(
                    harbor_payload=Trial.harbor_payload.op("||")(
                        {"marker": str(trial_id)}
                    )
                )
            )
        session.commit()
    expected: dict[str, object] = {
        "source": TEXT,
        "middle": "<absent>",
        "back": TEXT,
        "other": "<absent>",
        "graded_back": REFUSAL,
        "graded_bare": "<absent>",
        "graded": CUT,
        "refusal": REFUSAL,
        "code": "<absent>",
        "code_root": TEXT,
        "flag": "<absent>",
        "phase": "<absent>",
        "distinct_mid": "ValueError: B's own",
        "distinct_back": "<absent>",
        "verifier_mid": "grader crashed",
        "verifier_cut": "<absent>",
        "verifier_back": TEXT,
        "own": "ValueError: its own",
        "job_back": "<absent>",
    }
    return ids, expected


def _stored_messages(engine, ids: dict[str, UUID]) -> dict[str, object]:
    """Each seeded trial's failure text, with a stored null read as absent."""
    return {
        name: "<absent>" if text is None else text
        for name, text in _messages(engine, ids).items()
    }


def _payloads(engine, ids: dict[str, UUID]) -> dict[str, dict]:
    """Each seeded trial's payload but its failure text, which the migration may set."""
    with Session(engine) as session:
        rows = {
            trial_id: payload
            for trial_id, payload in session.execute(
                sa.select(Trial.trial_id, Trial.harbor_payload).where(
                    Trial.trial_id.in_(ids.values())
                )
            )
        }
    kept = {name: copy.deepcopy(rows[trial_id]) for name, trial_id in ids.items()}
    for payload in kept.values():
        payload[ATTEMPT_FAILURE_KEY].pop("message", None)
    return kept


def test_the_upgrade_restores_only_the_owners_cut_copies(database_url) -> None:
    """A retry of its submitter's failed run gets the root's text back; nothing else
    changes: another user's copy, a text of its own, any other payload key."""
    with temporary_migrated_database(database_url, purpose="restore-owner") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            ids, expected = _seed(engine)
            before = _stored_messages(engine, ids)
            payloads = _payloads(engine, ids)

            command.upgrade(config, "head")

            assert before == expected | {
                "back": "<absent>",
                "graded_back": CUT,
                "verifier_back": "<absent>",
            }
            assert _stored_messages(engine, ids) == expected
            assert _payloads(engine, ids) == payloads
        finally:
            engine.dispose()


def test_the_upgrade_loop_restores_every_row_across_batches(
    database_url, monkeypatch
) -> None:
    """The upgrade's own loop, two trials a batch, restores the rows one batch would."""
    with temporary_migrated_database(database_url, purpose="restore-batches") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        migration = _migration()
        monkeypatch.setattr(migration, "BATCH", 2)
        try:
            ids, expected = _seed(engine)
            payloads = _payloads(engine, ids)
            before = _stored_messages(engine, ids)
            with (
                engine.connect() as conn,
                Operations.context(MigrationContext.configure(conn)),
            ):
                migration.upgrade()

            # Three rows change, more than one batch holds, so a loop that stops
            # after its first batch leaves a cut copy behind.
            assert sum(before[key] != expected[key] for key in expected) == 3
            assert _stored_messages(engine, ids) == expected
            assert _payloads(engine, ids) == payloads
        finally:
            engine.dispose()
