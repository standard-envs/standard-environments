"""The WorkOS user lookup: one account's sign-in email by subject, or nothing."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ge_api.services.workos_users import WorkOSUsers, WorkOSUsersUnavailable

_FIXTURES = Path(__file__).parent / "fixtures" / "workos_users"
_KEY = "sk_test_synthetic-key-never-shown"
_SUBJECT = "user_01TESTUSER00000000000000"


def _recorded(name: str) -> httpx.Response:
    """The Staging response recorded under `name`, as an httpx response."""
    record = json.loads((_FIXTURES / f"{name}.json").read_text())
    return httpx.Response(record["status"], json=record["body"])


def _client(answer: httpx.Response, seen: list[httpx.Request] | None = None):
    """A lookup client whose every request gets `answer`."""

    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return answer

    return WorkOSUsers(_KEY, transport=httpx.MockTransport(handle))


async def test_the_recorded_user_yields_its_email() -> None:
    seen: list[httpx.Request] = []
    email = await _client(_recorded("get"), seen).email(_SUBJECT)
    assert email == "friend@example.com"
    assert seen[0].method == "GET"
    assert seen[0].url.path == f"/user_management/users/{_SUBJECT}"
    assert seen[0].headers["authorization"] == f"Bearer {_KEY}"


async def test_an_unknown_subject_yields_no_email() -> None:
    assert await _client(_recorded("get_unknown")).email(_SUBJECT) is None


async def test_a_user_with_no_email_field_yields_no_email() -> None:
    answer = httpx.Response(200, json={"object": "user", "id": _SUBJECT})
    assert await _client(answer).email(_SUBJECT) is None


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, json={"message": "Unauthorized"}),
        httpx.Response(500, json={"message": "boom"}),
        httpx.Response(302, headers={"location": "https://example.com"}),
        httpx.Response(200, content=b"x" * 1_000_001),
        httpx.Response(200, content=b"not json"),
    ],
)
async def test_a_refused_or_unreadable_answer_is_unavailable(answer) -> None:
    with pytest.raises(WorkOSUsersUnavailable) as raised:
        await _client(answer).email(_SUBJECT)
    assert _KEY not in str(raised.value)


async def test_a_timeout_is_unavailable() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = WorkOSUsers(_KEY, transport=httpx.MockTransport(handle))
    with pytest.raises(WorkOSUsersUnavailable):
        await client.email(_SUBJECT)


@pytest.mark.parametrize("subject", ["", "dev-admin", "user_../x", "user_" + "a" * 300])
async def test_a_subject_that_is_not_a_workos_user_id_sends_nothing(subject) -> None:
    seen: list[httpx.Request] = []
    assert await _client(_recorded("get"), seen).email(subject) is None
    assert seen == []
