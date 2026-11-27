"""A workflow's timers and passes as its history recorded them, across the latest
chain's runs."""

from __future__ import annotations

from temporalio.client import Client, WorkflowHistory


def _steps(history: WorkflowHistory) -> list[str]:
    """One run's timer starts (their length in seconds), timer ends ("fired" or
    "cancelled") and scheduled activities ("pass"), in history order."""
    steps: list[str] = []
    for event in history.events:
        if event.HasField("timer_started_event_attributes"):
            fire = event.timer_started_event_attributes.start_to_fire_timeout
            steps.append(str(round(fire.ToTimedelta().total_seconds())))
        elif event.HasField("timer_fired_event_attributes"):
            steps.append("fired")
        elif event.HasField("timer_canceled_event_attributes"):
            steps.append("cancelled")
        elif event.HasField("activity_task_scheduled_event_attributes"):
            steps.append("pass")
    return steps


async def timeline(client: Client, workflow_id: str) -> list[str]:
    """Steps of the latest chain's runs, oldest first, "continued" at each hand-over, so
    dispatch delay cannot move a step and overlapping timers show."""
    runs: list[list[str]] = []
    run_id: str | None = None
    while True:
        history = await client.get_workflow_handle(
            workflow_id, run_id=run_id
        ).fetch_history()
        runs.append(_steps(history))
        started = history.events[0].workflow_execution_started_event_attributes
        if not started.continued_execution_run_id:
            break
        run_id = started.continued_execution_run_id
    steps = runs.pop()
    while runs:
        steps += ["continued", *runs.pop()]
    return steps
