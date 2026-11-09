"""A runner receipt workflow's history in the shape Temporal retains it."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from temporalio.api.common.v1 import Payload, Payloads
from temporalio.api.enums.v1 import EventType
from temporalio.api.history.v1 import (
    HistoryEvent,
    WorkflowExecutionSignaledEventAttributes,
    WorkflowExecutionStartedEventAttributes,
)
from temporalio.converter import DataConverter

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings


async def retained_history(first: Any, *signals: Any) -> list[HistoryEvent]:
    """The start input, its workflow task events, then each later `record` signal."""
    encode = DataConverter.default.encode
    events = [
        HistoryEvent(
            event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED,
            workflow_execution_started_event_attributes=(
                WorkflowExecutionStartedEventAttributes(
                    input=Payloads(payloads=await encode([first]))
                )
            ),
        ),
        HistoryEvent(event_type=EventType.EVENT_TYPE_WORKFLOW_TASK_SCHEDULED),
        HistoryEvent(event_type=EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED),
        HistoryEvent(event_type=EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED),
    ]
    for receipt in signals:
        events.append(
            HistoryEvent(
                event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED,
                workflow_execution_signaled_event_attributes=(
                    WorkflowExecutionSignaledEventAttributes(
                        signal_name="record",
                        input=Payloads(payloads=await encode([receipt])),
                    )
                ),
            )
        )
    return events


def raw_record_signal(payload: Payload) -> HistoryEvent:
    """A `record` signal carrying a payload the receipt type may not decode."""
    return HistoryEvent(
        event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED,
        workflow_execution_signaled_event_attributes=(
            WorkflowExecutionSignaledEventAttributes(
                signal_name="record", input=Payloads(payloads=[payload])
            )
        ),
    )


def workerless_handle(events: list[HistoryEvent], **fields: Any) -> SimpleNamespace:
    """A handle serving history whose query times out, as with no worker polling."""

    async def fetch_history_events():
        """Yield the retained events in order."""
        for event in events:
            yield event

    return SimpleNamespace(
        fetch_history_events=fetch_history_events,
        query=AsyncMock(side_effect=TimeoutError()),
        **fields,
    )


def receipt_client(get_handle: Any) -> TemporalDatasetWorkflowClient:
    """A workflow client whose connection decodes payloads like the real one."""
    return TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=SimpleNamespace(
            get_workflow_handle=get_handle, data_converter=DataConverter.default
        ),
    )
