"""A rejected argument clear must not be confirmed by the old resident arguments."""

from __future__ import annotations

import asyncio
from uuid import UUID

from studio_optional_save_review_support import (
    _HeldStudioServer,
    _persisted_rows,
)
from studio_optional_save_review_support import (
    committed_studio_services as committed_studio_services,
)
from studio_optional_save_review_support import session as session
from test_studio_control_api import (
    UNSLOTH_STUDIO_MODELS,
    UNSLOTH_STUDIO_STATUS_IDLE,
    _create_studio_endpoint,
    _refresh,
)

from ge_api.testing import as_user


async def test_rejected_argument_clear_stays_failed_while_old_arguments_are_resident(
    client, users, api_app
) -> None:
    """A real empty argument request cannot recover while Studio reports old tokens."""
    headers = as_user(users["contributor"])
    model_id = UNSLOTH_STUDIO_MODELS["data"][0]["id"]
    old_arguments = ["--top-k", "1"]
    resident = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": model_id,
        "model_identifier": model_id,
        "is_gguf": True,
        "gguf_variant": "UD-IQ1_M",
        "context_length": 4096,
        "parallel_slots": 1,
        "requested_llama_extra_args": old_arguments,
    }
    rejection = "Studio rejected clearing extra arguments; old arguments remain"
    server = _HeldStudioServer(
        {
            ("GET", "/v1/status"): (200, resident),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (409, {"error": {"message": rejection}}),
            ("GET", "/v1/load-progress"): (200, {"phase": None}),
        }
    )
    api_app.state.endpoint_transport = server
    endpoint_id = await _create_studio_endpoint(client, headers)
    (before,) = (await _refresh(client, headers, endpoint_id))["models"]
    assert before["loaded"] is True
    assert before["load_options"]["settings"]["llama_extra_args"] == old_arguments
    base = f"/settings/endpoints/{endpoint_id}/models/{before['gateway_alias']}"
    accepted = await client.post(
        f"{base}/load",
        json={
            "context_length": 4096,
            "lanes": 1,
            "gguf_variant": "UD-IQ1_M",
            "llama_extra_args": [],
        },
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    handle = api_app.state.studio_loads[UUID(endpoint_id)]
    task = handle if isinstance(handle, asyncio.Task) else handle.task
    assert task is not None
    try:
        await asyncio.wait_for(server.reached.wait(), timeout=5)
    finally:
        server.release.set()
    await asyncio.wait_for(task, timeout=5)
    (dispatch,) = [call[3] for call in server.calls if call[2] == "/v1/load"]
    assert dispatch["model_path"] == model_id
    assert dispatch["max_seq_length"] == resident["context_length"]
    assert dispatch["n_parallel"] == resident["parallel_slots"]
    assert dispatch["gguf_variant"] == resident["gguf_variant"]
    assert dispatch["llama_extra_args"] == []
    assert resident["requested_llama_extra_args"] == old_arguments

    before_rows = (
        await _persisted_rows(api_app, endpoint_id)
        if isinstance(handle, asyncio.Task)
        else None
    )
    outcome = before_rows[0] if before_rows is not None else handle
    assert outcome.load_request_id == dispatch["load_request_id"]
    assert outcome.state == "failed"
    assert rejection in outcome.error

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.status_code == 200, listed.text
    (stored,) = listed.json()["models"]
    assert stored["loaded"] is False
    assert stored["load_options"]["requested"]["llama_extra_args"] == []
    assert stored["load_options"]["settings"]["llama_extra_args"] == old_arguments

    progress = await client.get(f"{base}/load-progress", headers=headers)
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed", (
        "Studio rejected the actual empty argument request and still reports old "
        f"arguments, but progress reported {progress.json()}"
    )
    assert rejection in progress.json()["error"]
    assert resident["requested_llama_extra_args"] == old_arguments
    if before_rows is not None:
        assert await _persisted_rows(api_app, endpoint_id) == before_rows

    # An unreported list is treated as empty, as it is in Studio's request shape.
    resident.pop("requested_llama_extra_args")
    cleared = await client.get(f"{base}/load-progress", headers=headers)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["state"] == "loaded"

    # Studio may report a text setting the request did not send.
    resident["cache_type_kv"] = "q4_0"
    extra_text = await client.get(f"{base}/load-progress", headers=headers)
    assert extra_text.status_code == 200, extra_text.text
    assert extra_text.json()["state"] == "loaded"
    if before_rows is not None:
        assert await _persisted_rows(api_app, endpoint_id) == before_rows

    # A report Studio sent and the adapter discarded may still hold the old arguments.
    resident["requested_llama_extra_args"] = ["--top-k", "1\x00"]
    discarded = await client.get(f"{base}/load-progress", headers=headers)
    assert discarded.status_code == 200, discarded.text
    assert discarded.json()["state"] == "failed"
    assert rejection in discarded.json()["error"]
