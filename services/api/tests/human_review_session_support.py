"""Scripted session, stub helpers and shared rows for the human-review unit tests.
Each test file keeps its own fixture, since each patches names in its own module.
"""

import hashlib
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.services.human_review_access import PRESENTATION_POLICY, _Scope
from ge_core.ports.identity import Principal, Role

REVIEWER = Principal(user_id="reviewer-1", role=Role.CONTRIBUTOR)
GROUP_ID, TASK_ID = uuid4(), uuid4()
COLLECTION_ID = uuid4()
PRESENTATION_ID = uuid4()
VERSION_ONE, VERSION_TWO = uuid4(), uuid4()
FAMILY = ("org", "task")
SCOPE = _Scope(
    benchmark_id=None, owner_id=REVIEWER.user_id, deployment="local", key="owner:x"
)
FIXED_NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
# Every session a test opens, so the test's teardown can find answers left unread.
OPENED: list[Any] = []
# Marks a get= answer the test never scripted, so a bare None is not one.
_UNSCRIPTED = object()


def _digest_of(label):
    """Return a `sha256:<hex>` digest of *label*, the shape production stores."""
    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


class _Result:
    """The rows one scripted query returns, read the way the functions read them."""

    def __init__(self, rows):
        """Keep the scripted rows in the order the query returns them."""
        self._rows = list(rows)

    def first(self):
        """Return the first row, or None when the query matched nothing."""
        return self._rows[0] if self._rows else None

    def tuples(self):
        """Read rows as tuples; the scripted rows already are tuples."""
        return self

    def all(self):
        """Return every scripted row."""
        return list(self._rows)


class _Session:
    """Answer each call in the order the function makes it, and keep what it writes."""

    def __init__(self, *, executes=(), scalar=(), scalars=(), get=_UNSCRIPTED):
        """Script the answers each kind of query returns, in call order."""
        self._executes = list(executes)
        self._scalar = list(scalar)
        self._scalars = list(scalars)
        self._get = get
        self._get_read = False
        self.added = []
        self.asked = []
        OPENED.append(self)

    async def execute(self, _statement):
        """Answer the next scripted query."""
        return _Result(self._executes.pop(0))

    async def scalar(self, statement):
        """Answer the next scripted single-row lookup, and keep what it asked."""
        self.asked.append(statement)
        return self._scalar.pop(0)

    async def scalars(self, statement):
        """Answer the next scripted list lookup, and keep what it asked."""
        self.asked.append(statement)
        return self._scalars.pop(0)

    async def get(self, _model, _key):
        """Answer a primary-key lookup with the one row the test gave."""
        self._get_read = True
        return None if self._get is _UNSCRIPTED else self._get

    def add(self, row):
        """Keep one row the function writes."""
        self.added.append(row)

    def add_all(self, rows):
        """Keep every row the function writes in one call."""
        self.added.extend(rows)

    async def flush(self):
        """Accept a flush; the rows are already kept."""

    def unread(self):
        """Return the scripted answers no query asked for, including the key lookup."""
        unread_get = [] if self._get is _UNSCRIPTED or self._get_read else [self._get]
        return [*self._executes, *self._scalar, *self._scalars, *unread_get]


def _session(**answers: Any) -> Any:
    """Build a scripted session; typed Any, as it stands in for AsyncSession."""
    return _Session(**answers)


def unread_answers():
    """Return the answers left unread across the opened sessions, then forget them."""
    unread = [answer for session in OPENED for answer in session.unread()]
    OPENED.clear()
    return unread


def _returning(value):
    """Build a stub that answers every call to a helper with *value*."""

    async def stub(*_args, **_kwargs):
        """Return the fixed value whatever the helper was called with."""
        return value

    return stub


def _collection(state="ready", coverage=(), round_number=1):
    """Build a real round row with the columns the read and decision branches use."""
    return HumanReviewCollection(
        collection_id=COLLECTION_ID,
        state=state,
        round_number=round_number,
        intended_count=3,
        coverage=list(coverage),
        task_org="org",
        task_name="task",
        renderer_policy_version="ge-blind-html-v1",
        owner_id=REVIEWER.user_id,
        scope_key=SCOPE.key,
        task_id=TASK_ID,
        task_digest=_digest_of("task"),
        inventory_digest=_digest_of("inventory"),
        contract_snapshot={},
        contract_digest=_digest_of("contract"),
        membership_digest=_digest_of("membership"),
    )


def _sample(**overrides):
    """Build a real frozen sample of one run, overridable per test."""
    fields = dict(
        sample_id=uuid4(),
        collection_id=COLLECTION_ID,
        slot_id=uuid4(),
        trial_id=uuid4(),
        job_id=uuid4(),
        attempt_number=1,
        configuration={"model": "m"},
        configuration_digest=_digest_of("config"),
        prepared_digest=_digest_of("prepared"),
        prepared_size=1,
        original_digest=_digest_of("original"),
        original_size=1,
        revised_digest=_digest_of("revised"),
        revised_size=1,
        redline_digest=_digest_of("redline"),
        redline_size=1,
        evidence={},
    )
    fields.update(overrides)
    return HumanReviewSample(**fields)


def _presentation(revision=0, revealed_at=None):
    """Build the reviewer's real presentation row on the shared round."""
    return HumanReviewPresentation(
        presentation_id=PRESENTATION_ID,
        collection_id=COLLECTION_ID,
        reviewer_id=REVIEWER.user_id,
        policy_version=PRESENTATION_POLICY,
        revision=revision,
        revealed_at=revealed_at,
    )


def _candidate(sample, label="A"):
    """Build a real candidate that points at one sample of the round."""
    return HumanReviewCandidate(
        candidate_id=uuid4(),
        presentation_id=PRESENTATION_ID,
        collection_id=COLLECTION_ID,
        sample_id=sample.sample_id,
        ordinal=0,
        label=label,
    )


def _visible(world):
    """List every trial of the round as visible to the reviewer."""
    return [sample.trial_id for sample in world.samples]
