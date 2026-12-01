"""STA-84: member email lookup and round sources keep the filters their siblings use."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators
from sqlalchemy.sql.selectable import Exists, ScalarSelect, Select

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.identity import can_sign_in
from ge_api.services.orgs import OrgRefused, add_member
from ge_api.services.round_completion import RoundCompletionRefused, _source_job
from ge_core.config import LIVE_LANES
from ge_core.ports.identity import Principal, Role

_CALLER = Principal(user_id="caller-1", role=Role.CONTRIBUTOR)
_EMAIL = "Person@Example.com"
_DIGESTS = frozenset({f"sha256:{'ab' * 32}"})
_REPLAY = "no run of this round is one you may replay"


def _sql(clause: sa.ClauseElement, *, where: bool = False) -> str:
    """Render *clause* with values inlined, the way the database would match a row."""
    # A predicate compiled on its own matches the WHERE, not the whole SELECT.
    target = getattr(clause, "whereclause", None) if where else None
    if target is None:
        target = clause
    return str(
        target.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


@dataclass(frozen=True)
class _Account:
    """One signed-in account the email lookup can return."""

    user_id: str
    email: str
    can_sign_in: bool


def _subquery(clause: object) -> bool:
    """Whether *clause* is a nested query with its own boolean polarity."""
    return isinstance(clause, (Select, Exists, ScalarSelect))


def _starts_subquery(clause: object) -> bool:
    """Whether *clause* is, or immediately wraps, an EXISTS or SELECT."""
    if _subquery(clause):
        return True
    if not isinstance(clause, sa.ClauseElement):
        return False
    return type(clause).__name__ == "Grouping" and any(
        _subquery(child) for child in clause.get_children()
    )


def _negation(clause: object) -> bool:
    """Whether *clause* is NOT of a boolean, rather than NOT of a subquery."""
    if not isinstance(clause, sa.ClauseElement):
        return False
    if getattr(clause, "operator", None) is not operators.inv:
        return False
    children = list(clause.get_children())
    return len(children) == 1 and not _starts_subquery(children[0])


def _collect(
    clause: object,
    expected: sa.ClauseElement,
    negated: bool,
    found: list[bool],
) -> None:
    """Record each *expected* match and whether a NOT wraps that match.

    NOT EXISTS starts a new query, so its NOT does not flip the inner predicate.
    """
    if not isinstance(clause, sa.ClauseElement):
        return
    if clause.compare(expected):
        found.append(negated)
        return
    if _subquery(clause):
        negated = False
    elif _negation(clause):
        negated = not negated
    for child in clause.get_children():
        _collect(child, expected, negated, found)


def _sense(clause: object, expected: sa.ClauseElement) -> int:
    """1 when *expected* is required, -1 when negated, and 0 when absent."""
    found: list[bool] = []
    _collect(clause, expected, False, found)
    if any(not negated for negated in found):
        return 1
    return -1 if found else 0


def _matching_accounts(statement: sa.Select[Any], rows: list[_Account]) -> list[str]:
    """The account ids *statement* would return from *rows*."""
    sql = _sql(statement, where=True)
    found = [row for row in rows if row.email.lower() in sql.lower()]
    sense = _sense(statement.whereclause, can_sign_in())
    if sense > 0:
        found = [row for row in found if row.can_sign_in]
    elif sense < 0:
        found = [row for row in found if not row.can_sign_in]
    return [row.user_id for row in found]


def _session_for_accounts(rows: list[_Account]) -> tuple[AsyncSession, list[str]]:
    """A session whose lookups return *rows*, recording the member id it inserts."""
    inserted: list[str] = []

    async def scalars(statement: sa.Select[Any]) -> SimpleNamespace:
        """Return the accounts this lookup's own predicate keeps."""
        found = _matching_accounts(statement, rows)
        return SimpleNamespace(all=lambda: found)

    async def execute(statement: sa.ClauseElement) -> None:
        """Record the member id on the insert."""
        inserted.append(_sql(statement))

    session = cast(
        AsyncSession,
        SimpleNamespace(
            scalars=scalars,
            execute=execute,
            flush=_async_return(None),
        ),
    )
    return session, inserted


async def test_add_member_adds_the_account_that_can_sign_in(monkeypatch) -> None:
    """A closed account that shares the email is not the member who gets added."""
    rows = [
        _Account("closed-user", _EMAIL, can_sign_in=False),
        _Account("live-user", _EMAIL, can_sign_in=True),
    ]
    session, inserted = _session_for_accounts(rows)
    monkeypatch.setattr("ge_api.services.orgs._owned", _async_return(SimpleNamespace()))
    monkeypatch.setattr("ge_api.services.orgs._view", _async_return(SimpleNamespace()))

    await add_member(session, "owner", "acme", _EMAIL)

    assert len(inserted) == 1
    assert "live-user" in inserted[0]
    assert "closed-user" not in inserted[0]


async def test_add_member_says_a_closed_account_cannot_sign_in(monkeypatch) -> None:
    """The only account for the email, one that cannot sign in, is refused as closed."""
    session, _inserted = _session_for_accounts(
        [_Account("closed-user", _EMAIL, can_sign_in=False)]
    )
    monkeypatch.setattr("ge_api.services.orgs._owned", _async_return(SimpleNamespace()))

    with pytest.raises(OrgRefused, match="cannot sign in") as caught:
        await add_member(session, "owner", "acme", _EMAIL)

    assert "nobody has signed in" not in str(caught.value)


async def test_add_member_says_when_nobody_has_the_email(monkeypatch) -> None:
    """An email with no account is refused as never signed in."""
    session, _inserted = _session_for_accounts([])
    monkeypatch.setattr("ge_api.services.orgs._owned", _async_return(SimpleNamespace()))

    with pytest.raises(OrgRefused, match="nobody has signed in"):
        await add_member(session, "owner", "acme", _EMAIL)


@dataclass(frozen=True)
class _Trial:
    """One trial document the follow-up lookup can return."""

    document: dict[str, Any]
    owner_only: bool = False
    submitted_by: str = ""
    finished: int = 0


@dataclass(frozen=True)
class _Job:
    """One source job the replay lookup can return."""

    job_id: str
    environment: str
    submitted_by: str
    harbor_job_config: dict[str, Any]
    trial_owner_only: bool = False
    trial_submitted_by: str = ""
    trials: tuple[_Trial, ...] = ()


def _overlay_owner_only(job: _Job) -> bool:
    """Whether *job*'s skill overlay is owner-only."""
    overlay = job.harbor_job_config.get("skill_overlay")
    return isinstance(overlay, dict) and overlay.get("owner_only") is True


def _run_arm() -> sa.ColumnElement[bool]:
    """The job-config owner-only arm a positive filter has to include."""
    return sa.func.coalesce(
        JobSubmission.harbor_job_config["owner_only"].as_boolean(), False
    )


def _overlay_arm() -> sa.ColumnElement[bool]:
    """The skill-overlay owner-only arm a positive filter has to include."""
    return sa.func.coalesce(
        JobSubmission.harbor_job_config["skill_overlay"]["owner_only"].as_boolean(),
        False,
    )


def _caller_arm() -> sa.ColumnElement[bool]:
    """The submitter exception the positive job filter binds to the caller."""
    return sa.func.coalesce(JobSubmission.submitted_by == _CALLER.user_id, False)


def _trial_arm() -> sa.ColumnElement[bool]:
    """The trial visibility arm a positive filter has to include."""
    return sa.or_(
        Trial.owner_only.is_(False),
        Trial.submitted_by == _CALLER.user_id,
    )


def _privacy_hides(job: _Job, clause: sa.ClauseElement) -> bool:
    """Whether the positive owner-only arms, not a negated copy, hide *job*."""
    if job.submitted_by == _CALLER.user_id and _sense(clause, _caller_arm()) > 0:
        return False
    run = _sense(clause, _run_arm()) > 0
    overlay = _sense(clause, _overlay_arm()) > 0
    return (job.harbor_job_config.get("owner_only") is True and run) or (
        _overlay_owner_only(job) and overlay
    )


def _trials(job: _Job) -> tuple[_Trial, ...]:
    """*job*'s own trials, or one trial built from its job-level fields."""
    if job.trials:
        return job.trials
    return (
        _Trial(
            {},
            owner_only=job.trial_owner_only,
            submitted_by=job.trial_submitted_by or job.submitted_by,
        ),
    )


def _trial_kept(trial: _Trial, clause: sa.ClauseElement) -> bool:
    """Whether this trial predicate, including a NOT around it, would return *trial*."""
    sense = _sense(clause, _trial_arm())
    if sense == 0:
        return True
    allowed = not trial.owner_only or trial.submitted_by == _CALLER.user_id
    return allowed if sense > 0 else not allowed


def _where(statement: sa.Select[Any]) -> sa.ClauseElement:
    """The statement's WHERE clause, or the statement when it has none."""
    target = getattr(statement, "whereclause", None)
    return statement if target is None else target


def _kept(job: _Job, clause: sa.ClauseElement, sql: str) -> bool:
    """Whether this lookup's lane and privacy structure would return *job*."""
    if "NOT IN" in sql:
        on_lane = job.environment not in LIVE_LANES
    elif "environment IN" in sql:
        on_lane = job.environment in LIVE_LANES
    else:
        on_lane = True
    if not on_lane or not any(_trial_kept(trial, clause) for trial in _trials(job)):
        return False
    return not _privacy_hides(job, clause)


def _job_named(sql: str, rows: list[_Job]) -> _Job:
    """The one job whose id this document lookup names."""
    chosen: list[_Job] = []
    seen: set[str] = set()
    for job in rows:
        if job.job_id in seen or f"'{job.job_id}'" not in sql:
            continue
        seen.add(job.job_id)
        chosen.append(job)
    if len(chosen) != 1:
        raise AssertionError(f"document lookup matched {sorted(seen)}")
    return chosen[0]


def _session_for_jobs(rows: list[_Job]) -> AsyncSession:
    """A session whose source and retired lookups return the jobs their SQL keeps."""

    async def execute(statement: sa.Select[Any]) -> SimpleNamespace:
        """Return kept source jobs, or the newest trial document that SQL keeps."""
        clause = _where(statement)
        if "GROUP BY" not in _sql(statement):
            job = _job_named(_sql(statement, where=True), rows)
            newest = max(
                (trial for trial in _trials(job) if _trial_kept(trial, clause)),
                key=lambda trial: trial.finished,
            )
            picked = (dict(newest.document), "digest-1")
            return SimpleNamespace(one=lambda: picked)
        sql = _sql(statement, where=True)
        kept = [job for job in rows if _kept(job, clause, sql)]
        return SimpleNamespace(all=lambda: [(job, 0, True) for job in kept])

    async def scalars(statement: sa.Select[Any]) -> list[str]:
        """Return the environments of the jobs this follow-up lookup keeps."""
        return [
            job.environment
            for job in rows
            if _kept(job, _where(statement), _sql(statement, where=True))
        ]

    return cast(AsyncSession, SimpleNamespace(execute=execute, scalars=scalars))


# Review note (PR 3072): the lane rule is a mock under a second. The fake returns
# the rows the query's predicate keeps, and the assertion is which job is replayed.
async def test_source_job_replays_the_job_the_caller_may_see(monkeypatch) -> None:
    """Another user's owner-only run, and an owner-only overlay, are not the replay."""
    monkeypatch.setattr(
        "ge_api.services.round_completion.execution_snapshot",
        lambda _job: None,
    )
    # The caller holds this overlay, so the privacy clause is what skips it.
    monkeypatch.setattr(
        "ge_api.services.round_completion.own_overlay_like",
        _async_return(True),
    )
    session = _session_for_jobs(
        [
            _Job("hidden-run", "docker", "other", {"owner_only": True}),
            _Job(
                "hidden-overlay",
                "docker",
                "other",
                {"skill_overlay": {"owner_only": True}},
            ),
            _Job("visible", "docker", "other", {}),
        ]
    )

    job, _document, _digest = await _source_job(session, _CALLER, _DIGESTS)

    assert job.job_id == "visible"


async def test_source_job_replays_the_callers_own_private_run(monkeypatch) -> None:
    """The caller still replays their own owner-only run."""
    monkeypatch.setattr(
        "ge_api.services.round_completion.execution_snapshot",
        lambda _job: None,
    )
    session = _session_for_jobs(
        [_Job("mine", "docker", _CALLER.user_id, {"owner_only": True})]
    )

    job, _document, _digest = await _source_job(session, _CALLER, _DIGESTS)

    assert job.job_id == "mine"


async def test_source_job_replays_the_callers_own_hidden_trial(monkeypatch) -> None:
    """A trial marked owner-only still replays when it belongs to the caller."""
    monkeypatch.setattr(
        "ge_api.services.round_completion.execution_snapshot",
        lambda _job: None,
    )
    session = _session_for_jobs(
        [
            _Job(
                "my-trial",
                "docker",
                "other",
                {},
                trial_owner_only=True,
                trial_submitted_by=_CALLER.user_id,
            )
        ]
    )

    job, _document, _digest = await _source_job(session, _CALLER, _DIGESTS)

    assert job.job_id == "my-trial"


async def test_source_job_skips_a_public_job_whose_trial_is_hidden(monkeypatch) -> None:
    """Someone else's owner-only trial does not make its public job the replay."""
    monkeypatch.setattr(
        "ge_api.services.round_completion.execution_snapshot",
        lambda _job: None,
    )
    session = _session_for_jobs(
        [
            _Job(
                "hidden-trial",
                "docker",
                "other",
                {},
                trial_owner_only=True,
                trial_submitted_by="other",
            ),
            _Job("visible", "docker", "other", {}),
        ]
    )

    job, _document, _digest = await _source_job(session, _CALLER, _DIGESTS)

    assert job.job_id == "visible"


async def test_source_job_replays_the_older_visible_trial_document(
    monkeypatch,
) -> None:
    """A newer owner-only trial on the same job does not supply the replay document."""
    monkeypatch.setattr(
        "ge_api.services.round_completion.execution_snapshot",
        lambda _job: None,
    )
    session = _session_for_jobs(
        [
            _Job(
                "mixed",
                "docker",
                "other",
                {},
                trials=(
                    _Trial({"which": "visible"}, finished=1),
                    _Trial(
                        {"which": "hidden"},
                        owner_only=True,
                        submitted_by="other",
                        finished=2,
                    ),
                ),
            )
        ]
    )

    job, document, _digest = await _source_job(session, _CALLER, _DIGESTS)

    assert job.job_id == "mixed"
    assert document == {"which": "visible"}


async def test_source_job_does_not_describe_a_hidden_live_job_as_missing() -> None:
    """The only live job, someone else's owner-only run, is not called a missing run."""
    session = _session_for_jobs(
        [_Job("hidden-run", "docker", "other", {"owner_only": True})]
    )

    with pytest.raises(RoundCompletionRefused, match=_REPLAY) as caught:
        await _source_job(session, _CALLER, _DIGESTS)

    message = str(caught.value)
    assert "no platform run" not in message
    assert "hidden-run" not in message
    assert "other" not in message


async def test_source_job_names_a_retired_lane_the_caller_can_see() -> None:
    """A visible retired lane is named, and a hidden live job does not change that."""
    session = _session_for_jobs(
        [
            _Job("hidden-run", "docker", "other", {"owner_only": True}),
            _Job("old-run", "ec2", "someone", {}),
        ]
    )

    with pytest.raises(
        RoundCompletionRefused, match="retired lane \\(ec2\\)"
    ) as caught:
        await _source_job(session, _CALLER, _DIGESTS)

    message = str(caught.value)
    assert _REPLAY in message
    assert "only" not in message
    assert "hidden-run" not in message
    assert "no platform run" not in message


async def test_source_job_does_not_name_a_hidden_retired_lane() -> None:
    """A retired lane on a job the caller cannot see is left out of the refusal."""
    session = _session_for_jobs(
        [_Job("secret", "awsbatch", "other", {"owner_only": True})]
    )

    with pytest.raises(RoundCompletionRefused, match=_REPLAY) as caught:
        await _source_job(session, _CALLER, _DIGESTS)

    assert "awsbatch" not in str(caught.value)


async def test_source_job_does_not_name_a_hidden_trials_retired_lane() -> None:
    """A retired lane comes from a trial the caller may see, not a hidden one."""
    session = _session_for_jobs(
        [
            _Job(
                "secret",
                "ec2",
                "other",
                {},
                trial_owner_only=True,
                trial_submitted_by="other",
            )
        ]
    )

    with pytest.raises(RoundCompletionRefused, match=_REPLAY) as caught:
        await _source_job(session, _CALLER, _DIGESTS)

    assert "ec2" not in str(caught.value)


def _async_return(value: object):
    """An async stand-in that returns *value* and ignores its arguments."""

    async def _call(*_args: object, **_kwargs: object) -> object:
        """Return the canned value."""
        return value

    return _call
