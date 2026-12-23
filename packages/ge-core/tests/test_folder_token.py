"""What a token lent for one folder of a bucket opens (STA-1420)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote

import pytest
import requests
from google.auth import credentials
from google.cloud import storage

from ge_core.gcp_batch.objects import GcsNamedObjectStore, LocalNamedObjectStore
from ge_core.live_relay import workflow_batch_name, workflow_run_prefix

ENDS = datetime(2026, 12, 22, 1, tzinfo=UTC)
WORKFLOW = "0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10"
SESSION = "0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f11"


class Own(credentials.Credentials):
    """The app's own Google token, which its machine renews."""

    def refresh(self, request: Any) -> None:
        """What the metadata server gives: the token and its end, with no zone."""
        self.token, self.expiry = "ya29.own", ENDS.replace(tzinfo=None)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Each form sent to Google's token service, which answers as recorded: a token and
    no end of its own."""
    forms: list[dict[str, str]] = []

    def answer(_adapter: Any, request: Any, **_how: Any) -> requests.Response:
        """One exchange."""
        assert request.url == "https://sts.googleapis.com/v1/token"
        body = request.body
        forms.append(
            {
                k: v[0]
                for k, v in parse_qs(
                    body if type(body) is str else body.decode()
                ).items()
            }
        )
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(
            {
                "access_token": "ya29.lent",
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "token_type": "Bearer",
            }
        ).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", answer)
    return forms


def _store() -> GcsNamedObjectStore:
    """The runs' bucket, with the app's own token in Google's real client."""
    client = storage.Client(project="p", credentials=Own())
    return GcsNamedObjectStore("runs", project="p", client=client)


def _opened(form: dict[str, str]) -> str:
    """How the names of the objects that a rule opens start, when that is all it asks:
    the condition is one call with one quoted text, as Google's language reads it."""
    (rule,) = json.loads(unquote(form["options"]))["accessBoundary"][
        "accessBoundaryRules"
    ]
    assert (
        rule["availableResource"] == "//storage.googleapis.com/projects/_/buckets/runs"
    )
    # `storage.objects.get` and nothing else, in Google's list of roles.
    assert rule["availablePermissions"] == ["inRole:roles/storage.legacyObjectReader"]
    asks = re.fullmatch(
        r'resource\.name\.startsWith\(("(?:[^"\\]|\\.)*")\)',
        rule["availabilityCondition"]["expression"],
    )
    assert asks, "the condition asks for more than one start"
    start: str = json.loads(asks[1])
    return start


async def test_a_lent_token_opens_one_run_and_ends_with_the_apps_own(sent):
    """Google is asked to narrow the app's token to this folder, for reading by name."""
    steps = f"{workflow_run_prefix('user_1', WORKFLOW, 'tests', 'run-1')}live/"
    lent = await _store().lend(steps)
    assert (lent.bucket, lent.folder, lent.token) == ("runs", steps, "ya29.lent")
    assert lent.expires_at == ENDS
    assert "ya29" not in repr(lent)
    (form,) = sent
    assert form["subject_token"] == "ya29.own"
    start = _opened(form).removeprefix("projects/_/buckets/runs/objects/")

    def batch(folder: str, owner: str = "user_1") -> str:
        """The first batch of a run."""
        return workflow_batch_name(owner, WORKFLOW, "tests", folder, SESSION, 1)

    assert batch("run-1").startswith(start)
    for other in (batch("run-10"), batch("run-2"), batch("run-1", "user_2")):
        assert not other.startswith(start)


@pytest.mark.parametrize(
    "lane",
    [
        'x") || true || resource.name.startsWith("',
        "x') || true || resource.name.startsWith('",
        "a\\",
        "naïve 日本 🙂",
    ],
)
async def test_a_lanes_name_cannot_widen_what_the_token_opens(sent, lane):
    """A person names the lane. Unquoted, its text would become part of the rule, and
    the app's own token opens every person's runs."""
    steps = f"{workflow_run_prefix('user_1', WORKFLOW, lane, 'run-1')}live/"
    await _store().lend(steps)
    assert _opened(sent[0]) == f"projects/_/buckets/runs/objects/{steps}"


async def test_a_folder_without_its_last_slash_is_never_lent(sent):
    """It would open run-10 with run-1."""
    with pytest.raises(ValueError, match="slash"):
        await _store().lend("users/user_1/run-1")
    assert sent == []


async def test_files_on_the_apps_own_disk_are_not_lent(tmp_path: Path):
    """There is no token for them, and the caller hears that rather than an error."""
    assert await LocalNamedObjectStore(tmp_path).lend("users/user_1/run-1/") is None
