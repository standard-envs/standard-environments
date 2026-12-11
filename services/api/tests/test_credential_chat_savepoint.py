"""Savepoint behavior for marking Task QA chats during a credential revocation."""

import logging
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, call
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncConnection

from ge_api.services import access_looks, credentials

CREDENTIAL_ID = UUID(int=1)
DEPLOYMENT = "test-deployment"


@pytest.mark.parametrize(("rowcount", "marked"), [(1, True), (0, False)])
async def test_chat_mark_is_scoped_and_runs_inside_savepoint(
    rowcount: int, marked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only this deployment's live chats spending the revoked credential are marked."""
    monkeypatch.setattr(access_looks, "current_deployment", lambda: DEPLOYMENT)
    connection = AsyncMock(spec=AsyncConnection)
    connection.execute.return_value = SimpleNamespace(rowcount=rowcount)

    assert await credentials._mark_chats_on(connection, CREDENTIAL_ID) is marked

    connection.execute.assert_awaited_once()
    (statement,) = connection.execute.await_args.args
    assert connection.mock_calls == [
        call.begin_nested(),
        call.begin_nested().__aenter__(),
        call.execute(statement),
        call.begin_nested().__aexit__(None, None, None),
    ]
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    update, predicates = sql.split(" WHERE ")
    assert update == "UPDATE task_qa_sessions SET look_at=now()"
    assert set(predicates.split(" AND ")) == {
        f"task_qa_sessions.deployment = '{DEPLOYMENT}'",
        "task_qa_sessions.status IN ('starting', 'running')",
        "task_qa_sessions.execution IS NOT NULL",
        f"task_qa_sessions.credential_id = '{CREDENTIAL_ID}'",
    }


async def test_failed_chat_mark_exits_savepoint_and_warns_with_error_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Send the error through the savepoint and keep driver text private."""
    driver_message = "driver detail with sensitive parameters"
    error = sa.exc.OperationalError(None, None, RuntimeError(driver_message))
    connection = AsyncMock(spec=AsyncConnection)
    connection.execute.side_effect = error

    with caplog.at_level(logging.WARNING, logger=credentials.__name__):
        assert await credentials._mark_chats_on(connection, CREDENTIAL_ID) is False

    connection.execute.assert_awaited_once()
    assert connection.mock_calls == [
        call.begin_nested(),
        call.begin_nested().__aenter__(),
        call.execute(ANY),
        call.begin_nested().__aexit__(type(error), error, ANY),
    ]
    (warning,) = caplog.records
    message = warning.getMessage()
    assert warning.levelno == logging.WARNING
    assert str(CREDENTIAL_ID) in message
    assert "OperationalError" in message
    assert driver_message not in message
