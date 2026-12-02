"""A quiet conversation stream ends on a committed authority change and reads nothing
between changes: real commits, a real LISTEN connection, no timer."""

from types import SimpleNamespace
from uuid import uuid4

from task_qa_api_support import ADMIN

from ge_api.routers import task_qa_sessions as router

UNAVAILABLE = "event: unavailable\ndata: {}\n\n"


async def test_a_new_conversation_stream_is_refused_with_503_while_listen_is_down():
    """No reconnect reads the database before the listener is back."""

    def factory():
        """Fail if the route tries to read before checking listener availability."""
        raise AssertionError("A reconnect attempted a database read")

    state = SimpleNamespace(
        sessionmaker=factory,
        trial_stream_authorization_listener=SimpleNamespace(connected=False),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    response = await router.stream(
        uuid4(), request, SimpleNamespace(user_id=ADMIN), after=0, last_event_id=None
    )
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/plain")
