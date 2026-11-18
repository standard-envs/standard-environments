"""A launch's pre-flight stage lines reach the log under each process's root level, the
API's WARNING included, so a slow launch's log names the stage that took its time."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

# One table of each process's root level serves the drain and stage-line tests, and
# importing a sibling test module is how this suite shares such tables
# (test_drain_timing imports test_campaign_cells).
from test_drain_timing import PROCESS_ROOT_LEVELS

from ge_api.schemas import SandboxSelection
from ge_api.services import run_group_lanes, sandbox
from ge_api.services.sandbox import resolve_run_group_sandboxes
from ge_core.config import Settings


@contextmanager
def _root_at(level: int | str) -> Iterator[None]:
    """Run with the root logger at *level*, as the process under test sets it."""
    root = logging.getLogger()
    before = root.level
    root.setLevel(level)
    try:
        yield
    finally:
        root.setLevel(before)


#: A stage line's stage, its context, then its elapsed whole ms.
_STAGE_FIELDS = re.compile(r"(?P<stage>\w+) context=.* elapsed_ms=\d+")


def _stages(caplog: pytest.LogCaptureFixture, prefix: str) -> list[str]:
    """The stage of each INFO *prefix* line *caplog* holds, in order; a line at another
    level or without its elapsed ms is not counted."""
    messages = (r.getMessage() for r in caplog.records if r.levelno == logging.INFO)
    lines = (m.removeprefix(prefix) for m in messages if m.startswith(prefix))
    return [f["stage"] for f in map(_STAGE_FIELDS.fullmatch, lines) if f]


@pytest.mark.parametrize("process", sorted(PROCESS_ROOT_LEVELS))
async def test_a_gcpbatch_resolve_logs_its_preflight_stages(
    session, caplog, monkeypatch, process
) -> None:
    """The bundle-read and image-map stages each log a line under the root level."""
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    with _root_at(PROCESS_ROOT_LEVELS[process]):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=Settings(),
            tasks=[],
            session=session,
        )

    assert _stages(caplog, "run-group preflight stage=") == [
        "admission_files",
        "image_map",
    ]


@pytest.mark.parametrize("process", sorted(PROCESS_ROOT_LEVELS))
async def test_an_image_publish_start_logs_its_stage(caplog, process) -> None:
    """Starting a dataset's image publish logs its stage under the root level."""

    async def publisher(_dataset: str) -> tuple[str, str | None]:
        """A publish that starts at once."""
        return "workflow", "run"

    with _root_at(PROCESS_ROOT_LEVELS[process]):
        started, failure = await sandbox._start_publish("acme/bench", publisher)

    assert (started, failure) == (("workflow", "run"), None)
    assert _stages(caplog, "run-group preflight stage=") == ["publish_start"]


def test_only_the_stage_lines_are_raised_to_info() -> None:
    """An INFO call on either module's own logger stays below the WARNING root."""
    with _root_at(PROCESS_ROOT_LEVELS["api"]):
        for module in (sandbox, run_group_lanes):
            assert not logging.getLogger(module.__name__).isEnabledFor(logging.INFO)


@pytest.mark.parametrize("process", sorted(PROCESS_ROOT_LEVELS))
async def test_the_gcpbatch_lane_check_logs_its_contract_check(
    session, caplog, monkeypatch, process
) -> None:
    """The whole remote-lane readiness check logs its line under each root level."""

    async def ready(_services: object, _session: object) -> list[str]:
        """No refusal reasons, so the lane is ready."""
        return []

    lane = replace(run_group_lanes.lane_for("gcpbatch"), readiness=ready)
    monkeypatch.setattr(run_group_lanes, "lane_for", lambda _provider: lane)
    with _root_at(PROCESS_ROOT_LEVELS[process]):
        reasons = await run_group_lanes.remote_lane_reasons(
            "gcpbatch", SimpleNamespace(), session
        )

    assert reasons == []
    assert _stages(caplog, "lane preflight stage=") == ["contract_check"]


async def test_a_lane_check_that_raises_still_logs_its_contract_check(
    session, caplog, monkeypatch
) -> None:
    """A registry call that fails still logs how long the check took."""

    async def unreachable(_services: object, _session: object) -> list[str]:
        """A registry that cannot be reached."""
        raise TimeoutError("registry")

    lane = replace(run_group_lanes.lane_for("gcpbatch"), readiness=unreachable)
    monkeypatch.setattr(run_group_lanes, "lane_for", lambda _provider: lane)
    with _root_at(PROCESS_ROOT_LEVELS["api"]), pytest.raises(TimeoutError):
        await run_group_lanes.remote_lane_reasons(
            "gcpbatch", SimpleNamespace(), session
        )

    assert _stages(caplog, "lane preflight stage=") == ["contract_check"]
