"""Role changes: who may receive one, and the contributor row an author gets."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import User
from ge_api.services.user_roles import (
    NoSuchUser,
    RoleChangeRefused,
    provision_contributor,
    set_people_role,
    set_role,
)
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Role


def _user(role: Role, *, active: bool = True, user_id: str = "account-1") -> User:
    """An account with the columns a role change reads."""
    return User(user_id=user_id, role=role, is_active=active)


class _Session:
    """The inserts a contributor provision attempts, and the user a role
    change loads."""

    def __init__(
        self,
        user: User | None = None,
        *,
        fail: str | None = None,
        reject_plain_handle: bool = False,
    ) -> None:
        """*fail* is a sqlstate every insert raises. A plain handle is the user id."""
        self.user = user
        self.committed_role = user.role if user else None
        self.fail = fail
        self.reject_plain_handle = reject_plain_handle
        self.inserted: list[dict[str, object]] = []
        self.in_savepoint = False
        self.aborted = False

    async def get(
        self, model: object, ident: object, *, populate_existing: bool = False
    ) -> User | None:
        """A cached role changes on an explicit reload after a concurrent commit."""
        assert model is User
        if self.user is not None and populate_existing:
            assert ident == self.user.user_id and self.committed_role is not None
            self.user.role = self.committed_role
        return self.user

    async def flush(self) -> None:
        """The role is already on the account."""

    def begin_nested(self) -> _Nested:
        """A savepoint that does not swallow the unique violation."""
        return _Nested(self)

    async def execute(self, statement: object) -> None:
        """Record a contributor insert, then maybe raise the staged violation."""
        if self.aborted:
            raise sa.exc.InvalidRequestError("this transaction is aborted")
        params = statement.compile().params
        if "handle" not in params:
            return
        self.inserted.append(dict(params))
        sqlstate = self.fail
        if self.reject_plain_handle and params["handle"] == params["user_id"]:
            sqlstate = "23505"
        if sqlstate is not None:
            if not self.in_savepoint:
                self.aborted = True
            error = sa.exc.IntegrityError(
                "insert", {}, SimpleNamespace(sqlstate=sqlstate)
            )
            raise error


class _Nested:
    """`begin_nested` as an async context that lets the error out."""

    def __init__(self, session: _Session) -> None:
        """The session this savepoint keeps usable."""
        self.session = session

    async def __aenter__(self) -> _Nested:
        """Open the savepoint."""
        self.session.in_savepoint = True
        return self

    async def __aexit__(self, *args: object) -> bool:
        """Close the savepoint and let the violation out."""
        self.session.in_savepoint = False
        del args
        return False


def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """The board and look writes are not the decision under test."""

    async def quiet(*args: object, **kwargs: object) -> None:
        """Do nothing."""
        del args, kwargs

    monkeypatch.setattr("ge_api.services.user_roles.lock_user_identities", quiet)
    monkeypatch.setattr("ge_api.services.user_roles.lock_board_keys", quiet)
    monkeypatch.setattr("ge_api.services.user_roles.mark_access_looks", quiet)
    monkeypatch.setattr("ge_api.services.user_roles.store_account_board_keys", quiet)
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_user_canonical_task_counts",
        quiet,
    )
    monkeypatch.setattr(
        "ge_api.services.user_roles.DatabasePrincipalRepository.read_principal",
        _present,
    )


async def _present(session: object, user_id: str) -> SimpleNamespace:
    """An identity that is still there."""
    del session
    return SimpleNamespace(user_id=user_id)


@pytest.mark.parametrize("target", [Role.DEV, Role.CONTRIBUTOR])
async def test_promotion_while_waiting_for_board_lock(
    monkeypatch: pytest.MonkeyPatch, target: Role
) -> None:
    """A promotion changes People eligibility and the operator's prior role."""
    _quiet(monkeypatch)
    user = _user(Role.CONTRIBUTOR)
    session = _Session(user)

    async def acquire(db: _Session) -> None:
        """The preceding writer commits before releasing the board lock."""
        db.committed_role = Role.ADMIN

    refresh = AsyncMock()
    monkeypatch.setattr("ge_api.services.user_roles.lock_board_keys", acquire)
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_user_canonical_task_counts",
        refresh,
    )
    if target is Role.DEV:
        with pytest.raises(RoleChangeRefused, match="admin"):
            await set_people_role(session, user.user_id, target)
        assert user.role is Role.ADMIN
        assert not session.inserted
        refresh.assert_not_awaited()
    else:
        before = await set_role(session, user.user_id, target)
        assert before is Role.ADMIN
        assert user.role is Role.CONTRIBUTOR
        refresh.assert_awaited_once_with(session, user.user_id)


async def test_a_missing_account_cannot_take_a_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a missing account is checked under the identity and board locks."""
    steps = MagicMock()
    steps.identities = AsyncMock()
    steps.boards = AsyncMock()
    steps.get = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "ge_api.services.user_roles.lock_user_identities", steps.identities
    )
    monkeypatch.setattr("ge_api.services.user_roles.lock_board_keys", steps.boards)
    with pytest.raises(NoSuchUser, match="account-1"):
        await set_role(steps, "account-1", Role.LAB)
    assert steps.mock_calls == [
        call.identities(steps, "account-1"),
        call.boards(steps),
        call.get(User, "account-1", populate_existing=True),
    ]


async def test_an_inactive_account_cannot_take_a_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inactive account is refused before its role changes."""
    _quiet(monkeypatch)
    user = _user(Role.LAB, active=False)
    with pytest.raises(RoleChangeRefused, match="inactive"):
        await set_role(_Session(user), user.user_id, Role.CONTRIBUTOR)
    assert user.role is Role.LAB


async def test_a_deleted_identity_cannot_take_a_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tombstone is refused even though the account row is still active."""
    _quiet(monkeypatch)

    async def gone(session: object, user_id: str) -> None:
        """The locked read finds no identity."""
        del session, user_id

    monkeypatch.setattr(
        "ge_api.services.user_roles.DatabasePrincipalRepository.read_principal",
        gone,
    )
    user = _user(Role.LAB)
    with pytest.raises(RoleChangeRefused, match="deleted identity"):
        await set_role(_Session(user), user.user_id, Role.ADMIN)
    assert user.role is Role.LAB


async def test_a_role_change_returns_the_role_the_account_had(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller hears the previous role, and the account now has the new one."""
    _quiet(monkeypatch)
    user = _user(Role.LAB)
    before = await set_role(_Session(user), user.user_id, Role.ADMIN)
    assert before is Role.LAB
    assert user.role is Role.ADMIN


async def test_an_authoring_role_records_a_qualifying_contributor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The accepted contributor insert is qualifying, and not the rejected handle."""
    _quiet(monkeypatch)
    user = _user(Role.LAB)
    session = _Session(user, reject_plain_handle=True)
    before = await set_role(session, user.user_id, Role.CONTRIBUTOR)
    assert before is Role.LAB
    assert user.role is Role.CONTRIBUTOR
    accepted = session.inserted[-1]
    assert accepted.get("status") is ContributorStatus.QUALIFYING
    assert accepted.get("user_id") == user.user_id
    assert accepted.get("handle") != user.user_id


async def test_a_dev_promotion_records_a_qualifying_contributor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lab account promoted to dev gets a qualifying contributor row."""
    _quiet(monkeypatch)
    user = _user(Role.LAB)
    session = _Session(user)
    before = await set_role(session, user.user_id, Role.DEV)
    assert before is Role.LAB
    assert user.role is Role.DEV
    assert [
        (row.get("user_id"), row.get("status"), row.get("handle"))
        for row in session.inserted
    ] == [(user.user_id, ContributorStatus.QUALIFYING, user.user_id)]


async def test_a_contributor_handle_collision_retries_with_a_new_handle() -> None:
    """The user id is a taken handle, so the next try uses another and succeeds."""
    session = _Session(reject_plain_handle=True)
    await provision_contributor(session, "account-1")
    handles = [row["handle"] for row in session.inserted]
    assert "account-1" in handles
    assert any(handle != "account-1" for handle in handles)


async def test_three_handle_collisions_give_up() -> None:
    """After three unique violations the account still has no contributor row."""
    session = _Session(fail="23505")
    with pytest.raises(RuntimeError, match="account-1"):
        await provision_contributor(session, "account-1")
    assert len(session.inserted) == 3


async def test_a_non_unique_insert_error_is_not_retried() -> None:
    """A violation that is not a taken handle propagates on the first try."""
    session = _Session(fail="23503")
    with pytest.raises(sa.exc.IntegrityError):
        await provision_contributor(session, "account-1")
    assert len(session.inserted) == 1


async def test_people_cannot_move_a_lab_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """People only moves contributor and dev, and the refusal names the current role."""
    _quiet(monkeypatch)
    user = _user(Role.LAB)
    with pytest.raises(RoleChangeRefused, match="lab"):
        await set_people_role(_Session(user), user.user_id, Role.CONTRIBUTOR)
    assert user.role is Role.LAB


async def test_people_cannot_give_a_contributor_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contributor asked for admin is refused, and stays a contributor."""
    _quiet(monkeypatch)
    user = _user(Role.CONTRIBUTOR)
    with pytest.raises(RoleChangeRefused, match="contributor"):
        await set_people_role(_Session(user), user.user_id, Role.ADMIN)
    assert user.role is Role.CONTRIBUTOR


async def test_people_can_move_a_contributor_to_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contributor becoming a dev is the previous role, and the account is a dev."""
    _quiet(monkeypatch)
    user = _user(Role.CONTRIBUTOR)
    session = _Session(user, reject_plain_handle=True)
    before = await set_people_role(session, user.user_id, Role.DEV)
    assert before is Role.CONTRIBUTOR
    assert user.role is Role.DEV


async def test_crossing_the_admin_line_refreshes_canonical_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crossing either way refreshes that account; a same-side change does not."""
    _quiet(monkeypatch)
    refreshed: list[str] = []

    async def record(session: object, user_id: str) -> None:
        """Remember whose counts were refreshed."""
        del session
        refreshed.append(user_id)

    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_user_canonical_task_counts",
        record,
    )
    crossing = _user(Role.LAB, user_id="account-1")
    await set_role(_Session(crossing), crossing.user_id, Role.ADMIN)
    assert refreshed == [crossing.user_id]
    assert crossing.role is Role.ADMIN
    staying = _user(Role.ADMIN, user_id="account-2")
    await set_role(_Session(staying), staying.user_id, Role.DEV)
    assert refreshed == [crossing.user_id]
    assert staying.user_id not in refreshed
    assert staying.role is Role.DEV
    demoted = _user(Role.ADMIN, user_id="account-3")
    await set_role(_Session(demoted), demoted.user_id, Role.LAB)
    assert refreshed == [crossing.user_id, demoted.user_id]
    assert demoted.role is Role.LAB
