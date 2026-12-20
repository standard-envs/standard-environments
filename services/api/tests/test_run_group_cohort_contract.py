"""Cohort route compatibility for ineligible groups."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from ge_api.routers import run_groups
from ge_api.schemas import RunGroupCohortIneligibleRead, RunGroupCohortRead
from ge_api.services.run_groups import (
    RunGroupCohortIneligible,
    RunGroupNotFound,
    _frozen_build,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "run group has no frozen comparison fingerprint",
        "Not comparable: every run must finish with a graded result.",
    ],
)
async def test_opted_in_ineligible_cohort_preserves_reason(monkeypatch, reason):
    """An opted-in reader receives only the service's ineligibility reason."""
    monkeypatch.setattr(
        run_groups,
        "read_run_group_cohort",
        AsyncMock(side_effect=RunGroupCohortIneligible(reason)),
    )

    result = await run_groups.get_run_group_cohort(
        principal=object(),
        session=object(),
        settings=SimpleNamespace(max_page_size=100),
        group_id=UUID(int=1),
        limit=50,
        offset=0,
        include_ineligible=True,
    )

    assert result.model_dump() == {"ineligible_reason": reason}


@pytest.mark.asyncio
async def test_ineligible_cohort_remains_409_by_default(monkeypatch):
    """Existing callers retain the original conflict and reason."""
    reason = "run group has no frozen comparison fingerprint"
    monkeypatch.setattr(
        run_groups,
        "read_run_group_cohort",
        AsyncMock(side_effect=RunGroupCohortIneligible(reason)),
    )
    with pytest.raises(HTTPException) as error:
        await run_groups.get_run_group_cohort(
            object(), object(), SimpleNamespace(max_page_size=100), UUID(int=1), 50, 0
        )
    assert error.value.status_code == 409
    assert error.value.detail == reason


@pytest.mark.asyncio
async def test_eligible_cohort_retains_paging(monkeypatch):
    """The opt-in does not alter successful cohort data or pagination."""
    cohort = RunGroupCohortRead(
        comparison_fingerprint={"version": "v1", "digest": "digest"},
        contributor_count=1,
        run_count=2,
        limit=3,
        offset=1,
        members=[],
    )
    read = AsyncMock(return_value=cohort)
    monkeypatch.setattr(run_groups, "read_run_group_cohort", read)
    principal, session, group_id = object(), object(), UUID(int=1)
    result = await run_groups.get_run_group_cohort(
        principal, session, SimpleNamespace(max_page_size=100), group_id, 3, 1, True
    )
    assert result is cohort
    read.assert_awaited_once_with(session, group_id, principal, limit=3, offset=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("opted_in", [False, True])
async def test_inaccessible_anchor_remains_404(monkeypatch, opted_in):
    """An unreadable anchor is still refused before eligibility."""
    monkeypatch.setattr(
        run_groups,
        "read_run_group_cohort",
        AsyncMock(side_effect=RunGroupNotFound("missing")),
    )
    with pytest.raises(HTTPException) as error:
        await run_groups.get_run_group_cohort(
            object(),
            object(),
            SimpleNamespace(max_page_size=100),
            UUID(int=1),
            50,
            0,
            opted_in,
        )
    assert error.value.status_code == 404
    assert error.value.detail == "missing"


@pytest.mark.asyncio
async def test_other_refusals_and_errors_propagate(monkeypatch):
    """The opt-in cannot convert other failures to ineligibility."""
    for failure in (
        HTTPException(status_code=403, detail="refused"),
        RuntimeError("failed"),
    ):
        monkeypatch.setattr(
            run_groups, "read_run_group_cohort", AsyncMock(side_effect=failure)
        )
        with pytest.raises(type(failure)) as error:
            await run_groups.get_run_group_cohort(
                object(),
                object(),
                SimpleNamespace(max_page_size=100),
                UUID(int=1),
                50,
                0,
                True,
            )
        assert error.value is failure


def test_ineligible_variant_rejects_extra_fields():
    """The ineligible wire variant cannot be confused with a cohort."""
    with pytest.raises(ValidationError):
        RunGroupCohortIneligibleRead(ineligible_reason="reason", run_count=1)


def test_a_cohort_is_not_split_by_the_window_or_compaction() -> None:
    """Self-hosted runs on a 32k and a 128k window are one build; another
    quantization is not."""

    def route(context_length: int, quantization: str) -> SimpleNamespace:
        """A self-hosted route frozen with this window and quantization."""
        return SimpleNamespace(
            model="self-hosted/qwen/qwen3.8-27b",
            model_quantization=quantization,
            model_context_length=context_length,
            model_load_settings=None,
        )

    assert _frozen_build(route(32768, "Q4_K_M")) == _frozen_build(
        route(131072, "Q4_K_M")
    )
    assert _frozen_build(route(32768, "Q4_K_M")) != _frozen_build(route(32768, "Q8_0"))
