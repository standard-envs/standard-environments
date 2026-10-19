"""Broker request ownership lasts only while its associated task is active."""

import asyncio
import json

import pytest

from ge_core.agy_conversation import AgyConversation


async def _until(condition):
    """Wait for a broker transition without allowing a stalled test to hang."""
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.005)


def _request(harness, identifier):
    """Publish a valid active-turn request with a predictable mailbox path."""
    path = harness.mailbox / (f"{identifier:032x}.request")
    path.write_text(
        json.dumps(
            {
                "id": identifier,
                "method": "tools/call",
                "_ge_epoch": harness.epoch,
                "params": {"name": "ge", "arguments": {"id": identifier}},
            }
        )
    )
    return path


@pytest.mark.parametrize("outcome", ["success", "cancelled", "failed"])
async def test_completed_request_paths_are_released(tmp_path, outcome):
    """Completion, cancellation and publication failure release path ownership."""
    calls, release = [], asyncio.Event()

    async def tool(name, arguments):
        """Hold the first request until the selected task outcome is triggered."""
        calls.append(arguments["id"])
        await release.wait()
        return {}

    harness = AgyConversation([], tool, cwd=str(tmp_path))
    harness.mailbox.mkdir()
    harness.active, harness.epoch, harness.tools = True, "turn", {"ge": {}}
    path = _request(harness, 1)
    response = path.with_suffix(".response")
    if outcome == "failed":
        response.mkdir()
    harness.broker = asyncio.create_task(harness._broker())
    try:
        await _until(lambda: len(calls) == 1)
        task = next(iter(harness.tool_tasks))
        if outcome == "cancelled":
            task.cancel()
        else:
            release.set()
        await asyncio.gather(task, return_exceptions=True)
        await _until(lambda: not harness.tool_tasks)
        assert not path.exists()
        if outcome == "failed":
            assert await harness.events.get() == {"event": "transport_error"}
            response.rmdir()
            path.with_suffix(".partial").unlink()
        else:
            result = json.loads(response.read_text())
            assert ("error" in result) == (outcome == "cancelled")
            response.unlink()
        release.set()
        _request(harness, 1)
        await _until(lambda: len(calls) == 2)
        await _until(lambda: not harness.tool_tasks)
        assert "result" in json.loads(response.read_text())
        assert harness.events.empty()
    finally:
        await harness.close()


async def test_broker_deduplicates_active_paths_and_caps_inflight_tasks(tmp_path):
    """Repeated scans serve each active path once and admit at most eight tasks."""
    calls = []
    releases = {identifier: asyncio.Event() for identifier in range(9)}

    async def tool(name, arguments):
        """Keep every admitted request active until its own release event fires."""
        identifier = arguments["id"]
        calls.append(identifier)
        await releases[identifier].wait()
        return {}

    harness = AgyConversation([], tool, cwd=str(tmp_path))
    harness.mailbox.mkdir()
    harness.active, harness.epoch, harness.tools = True, "turn", {"ge": {}}
    for identifier in releases:
        _request(harness, identifier)
    harness.broker = asyncio.create_task(harness._broker())
    try:
        await _until(lambda: len(calls) >= 8)
        await asyncio.sleep(0.06)
        assert len(calls) == len(set(calls)) == len(harness.tool_tasks) == 8
        waiting = (set(releases) - set(calls)).pop()
        releases[calls[0]].set()
        await _until(lambda: waiting in calls)
        await asyncio.sleep(0.06)
        assert len(calls) == len(set(calls)) == 9
        assert len(harness.tool_tasks) == 8
        for release in releases.values():
            release.set()
        await _until(lambda: not harness.tool_tasks)
        assert not list(harness.mailbox.glob("*.request"))
        assert len(list(harness.mailbox.glob("*.response"))) == 9
        assert harness.events.empty()
    finally:
        await harness.close()
