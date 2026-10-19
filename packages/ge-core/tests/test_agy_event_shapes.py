"""Malformed Antigravity event shapes must not end a live turn."""

import asyncio
import sys

from ge_core.agy_conversation import AgyConversation

EVENT_SERVER = r"""
import json, sys

def send(value):
    print(json.dumps(value), flush=True)

send({'event': 'init', 'conversation_id': 'native-agy', 'init': {}})
for line in sys.stdin:
    send(None)
    send([])
    send({'event': 'step_update'})
    send({'event': 'step_update', 'step_update': None})
    send({'event': 'step_update', 'step_update': []})
    send({'event': 'result'})
    send({'event': 'result', 'result': None})
    send({'event': 'result', 'result': []})
    send({'event': 'result', 'result': {
        'status': 'SUCCESS',
        'usage': {
            'input_tokens': 11,
            'cache_read_tokens': 2,
            'output_tokens': 5,
        },
    }})
"""


async def test_malformed_stream_events_wait_for_valid_terminal_result(tmp_path):
    """Invalid event payloads do not fail a turn or change its usage baseline."""

    async def tool(name, arguments):
        """Provide no tools while exercising native event parsing."""
        return {}

    harness = AgyConversation(
        [sys.executable, "-u", "-c", EVENT_SERVER], tool, cwd=str(tmp_path)
    )
    try:
        await harness.open(
            thread_id=None,
            model="fixture",
            instructions="",
            tools=[],
        )
        async with asyncio.timeout(5):
            events = [event async for event in harness.turn("exercise stream")]

        assert events == [
            {
                "kind": "completed",
                "payload": {
                    "usage": {
                        "input_tokens": 13,
                        "cached_input_tokens": 2,
                        "output_tokens": 5,
                    },
                    "error": None,
                },
            }
        ]
        assert harness.usage == {
            "input_tokens": 13,
            "cached_input_tokens": 2,
            "output_tokens": 5,
        }
    finally:
        await harness.close()
