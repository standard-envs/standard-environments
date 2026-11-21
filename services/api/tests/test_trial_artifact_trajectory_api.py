"""Focused API tests for streamed ATIF trajectory downloads."""

from __future__ import annotations

import io
import json
import os
from contextlib import nullcontext
from pathlib import Path

import pytest
from test_trial_artifacts_api import RUNNER, _private, _run, _task

import ge_api.services.trial_artifacts as trial_artifacts
from ge_api.services.trial_artifacts import (
    _DOWNLOAD_READ_BYTES,
    _LocalFile,
    _scrubbed_json_file_chunks,
)
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


async def test_a_downloaded_trajectory_masks_the_runs_opaque_credential(
    client, api_app, session, users, tmp_path
) -> None:
    """TM-03: a saved key with no vendor prefix inside a trajectory's JSON string is
    masked in the streamed download, which stays valid JSON."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    task = await _task(session, name="opaque-json", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [opaque]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    recorded = json.loads(trajectory.read_text())
    step = {"step_id": 1, "source": "agent", "message": f"X-Api-Key: {opaque} sent"}
    trajectory.write_text(json.dumps({**recorded, "steps": [step]}))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert opaque not in response.text
    [served] = response.json()["steps"]
    assert served == {**step, "message": "X-Api-Key: [redacted:credential] sent"}


async def test_a_long_clean_trajectory_download_keeps_its_envelope(
    client, api_app, session, users, tmp_path
) -> None:
    """A large clean ATIF download keeps its metadata and steps intact."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.benchmark_agents.artifacts import messages_to_atif

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    task = await _task(
        session, name="long-clean-atif", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = messages_to_atif(
        [
            {
                "role": "assistant",
                "content": "checking the file " + "x" * (span + 500),
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": "tool result " + "x" * (span + 500),
            },
            {
                "role": "assistant",
                "content": "ordinary content " + "x" * (span + 500),
            },
        ],
        name="codex",
        model="test-model",
        revision="1.0",
        session="session-2449",
        status="completed",
        usage={},
        tool_definitions=[],
    )
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert response.json() == document


def test_trajectory_json_stream_reads_a_large_tool_free_document_once(
    tmp_path, monkeypatch
) -> None:
    """A tool-free transcript streams after one source pass, without a pre-scan."""
    from ge_core.scrubber import Scrubber

    target_size = 8_469_464
    steps = [
        {"step_id": index, "source": "agent", "message": "x" * 1_000}
        for index in range(8_000)
    ]
    document = {"agent": {"tool_definitions": []}, "steps": steps}
    encoded = json.dumps(document, separators=(",", ":")).encode()
    steps[-1]["message"] += "x" * (target_size - len(encoded))
    expected = json.dumps(document, separators=(",", ":")).encode()
    assert len(expected) == target_size
    path = tmp_path / "trajectory.json"
    path.write_bytes(expected)
    _private(path)
    descriptor = os.open(path, os.O_RDONLY)
    opened = _LocalFile(descriptor, os.fstat(descriptor))
    bytes_read = 0
    original_chunks = opened.chunks

    def counted_chunks():
        """Count bytes read from this artifact descriptor."""
        nonlocal bytes_read
        for chunk in original_chunks():
            bytes_read += len(chunk)
            yield chunk

    monkeypatch.setattr(opened, "chunks", counted_chunks)
    credential = json.dumps(
        {
            "refresh_token": "saved-composite-token",
            "account": "acct-1",
            "email": "someone@example.com",
        }
    )
    stream = _scrubbed_json_file_chunks(
        opened, Scrubber([credential]), preserve_atif_structure=True
    )
    first = next(stream)
    assert bytes_read <= 2 * _DOWNLOAD_READ_BYTES
    result = first + "".join(stream)

    assert bytes_read == target_size
    assert json.loads(result) == document


def test_parameter_schema_staging_stays_within_the_source_size(monkeypatch) -> None:
    """Staging many short schema tokens uses no more bytes than their source."""
    document = {
        "agent": {
            "tool_definitions": [
                {"type": "function", "function": {"parameters": {"enum": [0] * 1_000}}}
            ]
        }
    }
    encoded = json.dumps(document, separators=(",", ":")).encode()
    spool = io.BytesIO()
    monkeypatch.setattr(
        trial_artifacts.tempfile,
        "TemporaryFile",
        lambda **_kwargs: nullcontext(spool),
    )
    schema_drafts: list[bool] = []
    replayed = []
    spool_size = 0
    for event in trial_artifacts._draft3_schema_events(
        trial_artifacts._json_events(trial_artifacts._JsonTokens([encoded.decode()])),
        schema_drafts,
    ):
        if spool_size == 0 and spool.getbuffer():
            spool_size = len(spool.getbuffer())
        replayed.append(event)

    assert spool_size <= len(encoded)
    assert schema_drafts == [False]
    assert json.loads("".join(token for _, token, _ in replayed)) == document


async def test_download_keeps_over_span_function_parameter_schemas_and_masks_defaults(
    client, api_app, session, users, tmp_path
) -> None:
    """Direct and wrapped tool schemas retain structure and mask nested credentials."""
    from jsonschema import Draft7Validator, Draft202012Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    dependent_required = [f"dependent_{index:03d}" for index in range(16)]
    oversized_login = {
        **saved_login,
        "extra_metadata": "x" * (span + 500),
    }
    task = await _task(
        session, name="long-tool-schemas", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "dependentRequired": {"request": dependent_required},
                    "description": "x" * (span + 500),
                    "default": oversized_login,
                    "properties": {
                        "request": {
                            "type": "object",
                            "description": "x" * (span + 500),
                            "default": saved_login,
                            "properties": {"path": {"type": "string"}},
                        },
                        "object_items": {
                            "type": "array",
                            "items": {
                                "description": "x" * (span + 500),
                                "default": saved_login,
                            },
                        },
                    },
                    "allOf": [
                        {
                            "properties": {
                                "filter": {
                                    "type": "object",
                                    "default": saved_login,
                                }
                            }
                        }
                    ],
                    "dependencies": {
                        "request": {
                            "description": "x" * (span + 500),
                            "properties": {"session": {"default": saved_login}},
                        },
                        "path": ["basePath"],
                    },
                },
            },
        },
        {
            "type": "function",
            "name": "search_files",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "object",
                        "description": "x" * (span + 500),
                        "default": saved_login,
                    },
                    "array_items": {
                        "type": "array",
                        "items": [
                            {
                                "description": "x" * (span + 500),
                                "default": saved_login,
                            }
                        ],
                    },
                },
            },
        },
    ]
    trajectory.write_text(json.dumps(document))
    expected_document = json.loads(trajectory.read_text())
    expected_function = expected_document["agent"]["tool_definitions"][0]["function"]
    expected_function["parameters"]["default"] = "[redacted:credential]"
    expected_function["parameters"]["properties"]["request"]["default"] = (
        "[redacted:credential]"
    )
    expected_function["parameters"]["properties"]["object_items"]["items"][
        "default"
    ] = "[redacted:credential]"
    expected_function["parameters"]["allOf"][0]["properties"]["filter"]["default"] = (
        "[redacted:credential]"
    )
    expected_function["parameters"]["dependencies"]["request"]["properties"]["session"][
        "default"
    ] = "[redacted:credential]"
    expected_document["agent"]["tool_definitions"][1]["parameters"]["properties"][
        "query"
    ]["default"] = "[redacted:credential]"
    expected_document["agent"]["tool_definitions"][1]["parameters"]["properties"][
        "array_items"
    ]["items"][0]["default"] = "[redacted:credential]"

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result == expected_document
    assert result["agent"]["tool_definitions"][0]["function"]["parameters"][
        "dependentRequired"
    ] == {"request": dependent_required}
    Draft202012Validator.check_schema(
        result["agent"]["tool_definitions"][0]["function"]["parameters"]
    )
    Draft7Validator.check_schema(result["agent"]["tool_definitions"][1]["parameters"])


async def test_download_fails_closed_on_duplicate_key_credential_objects(
    client, api_app, session, users, tmp_path
) -> None:
    """Duplicate-key objects fail closed when they could conceal a saved credential."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    task = await _task(
        session, name="duplicate-key-credential", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {"name": "read_file", "duplicate_saved_login": None},
        }
    ]
    serialized = json.dumps(document)
    placeholder = '"duplicate_saved_login": null'
    duplicate_login = (
        '{"refresh_token":'
        + json.dumps("x" * (span + 1))
        + ',"refresh_token":'
        + json.dumps(saved_login["refresh_token"])
        + ',"account":'
        + json.dumps(saved_login["account"])
        + ',"email":'
        + json.dumps(saved_login["email"])
        + "}"
    )
    assert json.loads(duplicate_login) == saved_login
    assert serialized.count(placeholder) == 1
    trajectory.write_text(
        serialized.replace(placeholder, '"duplicate_saved_login":' + duplicate_login)
    )

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert (
        response.json()["agent"]["tool_definitions"][0]["function"][
            "duplicate_saved_login"
        ]
        == "[redacted:credential]"
    )
    assert "acct-1" not in response.text
    assert "someone@example.com" not in response.text


async def test_download_keeps_duplicate_schema_declarations_strict(
    client, api_app, session, users, tmp_path
) -> None:
    """A late duplicate `$schema` cannot enable the Draft 3 dependency exception."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    task = await _task(
        session, name="duplicate-schema-declaration", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {"type": "function", "function": {"name": "billing", "parameters": None}}
    ]
    serialized = json.dumps(document)
    parameters = (
        '{"$schema":"http://json-schema.org/draft-03/schema#",'
        f'"description":{json.dumps("x" * (span + 500))},'
        '"dependencies":{"credit_card":"billing_address"},'
        '"$schema":"http://json-schema.org/draft-07/schema#"}'
    )
    placeholder = '"parameters": null'
    assert serialized.count(placeholder) == 1
    trajectory.write_text(serialized.replace(placeholder, '"parameters":' + parameters))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()["agent"]["tool_definitions"][0]["function"]["parameters"]
    assert result["dependencies"] == {"credit_card": "[redacted:credential]"}
    assert "billing_address" not in response.text


@pytest.mark.parametrize(
    "draft3_uri",
    [
        "http://json-schema.org/draft-03/schema#",
        "http://json-schema.org/draft-03/schema",
    ],
)
async def test_download_preserves_explicit_draft_3_dependency_strings(
    client, api_app, session, users, tmp_path, draft3_uri
) -> None:
    """Only explicitly declared Draft 3 dependency strings retain property names."""
    from jsonschema import Draft3Validator, Draft7Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    parameters = {
        "dependencies": {"credit_card": "billing_address"},
        "$schema": draft3_uri,
        "type": "object",
        "properties": {
            "credit_card": {"type": "string"},
            "billing_address": {"type": "string"},
        },
    }
    newer_parameters = {
        "$schema": Draft7Validator.META_SCHEMA["$schema"],
        "type": "object",
        "dependencies": {"credit_card": "billing_address"},
    }
    task = await _task(
        session, name="draft-3-dependency-string", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {"name": "billing", "parameters": parameters},
        },
        {"name": "newer", "parameters": newer_parameters},
    ]
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    definitions = response.json()["agent"]["tool_definitions"]
    result = definitions[0]["function"]["parameters"]
    assert result["dependencies"] == {"credit_card": "billing_address"}
    Draft3Validator.check_schema(result)
    instance = {"credit_card": "4111", "billing_address": "street"}
    original_validator = Draft3Validator(parameters)
    downloaded_validator = Draft3Validator(result)
    assert original_validator.is_valid(instance)
    assert downloaded_validator.is_valid(instance)
    assert not downloaded_validator.is_valid({"credit_card": "4111"})
    assert definitions[1]["parameters"]["dependencies"]["credit_card"] == (
        "[redacted:credential]"
    )


async def test_download_keeps_over_span_step_metrics_and_call_details(
    client, api_app, session, users, tmp_path
) -> None:
    """Over-span step metadata streams with nested credentials masked."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.benchmark_agents.artifacts import messages_to_atif

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    task = await _task(
        session, name="oversized-step-metadata", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = messages_to_atif(
        [
            {
                "role": "assistant",
                "content": "read file",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            }
        ],
        name="codex",
        model="test-model",
        revision="1.0",
        session="session-2449",
        status="completed",
        usage={},
        tool_definitions=[],
    )
    long_value = "x" * (span + 500)
    document["steps"][0]["metrics"] = {
        "prompt_tokens": 123,
        "completion_tokens": 45,
        "extra": {"source": long_value},
    }
    document["steps"][0]["tool_calls"][0]["extra"] = {
        "raw_payload": long_value,
        "saved_login": saved_login,
    }
    document["steps"][0].setdefault("extra", {})["tool_call_details"] = {
        "call-1": {
            "raw_arguments": long_value,
            "item_type": "custom_tool_call",
            "status": "completed",
            "saved_login": saved_login,
        }
    }
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result_step = response.json()["steps"][0]
    assert result_step["metrics"] == document["steps"][0]["metrics"]
    assert result_step["tool_calls"][0]["extra"]["raw_payload"] == long_value
    assert result_step["tool_calls"][0]["extra"]["saved_login"] == (
        "[redacted:credential]"
    )
    assert result_step["extra"]["tool_call_details"]["call-1"]["raw_arguments"] == (
        long_value
    )
    assert result_step["extra"]["tool_call_details"]["call-1"]["saved_login"] == (
        "[redacted:credential]"
    )


async def test_download_keeps_over_span_draft_7_dependency_arrays(
    client, api_app, session, users, tmp_path
) -> None:
    """An over-span Draft 7 dependency list survives with credentials still masked."""
    from jsonschema import Draft7Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    dependency_names = [f"dependent_{index:03d}" for index in range(16)]
    parameters = {
        "type": "object",
        "description": "x" * (span + 500),
        "dependencies": {"request": dependency_names},
        "properties": {"auth": {"default": saved_login}},
    }
    task = await _task(
        session, name="long-draft-7-dependencies", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {"name": "dependent", "parameters": parameters},
        }
    ]
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()["agent"]["tool_definitions"][0]["function"]["parameters"]
    assert result["dependencies"]["request"] == dependency_names
    assert result["properties"]["auth"]["default"] == "[redacted:credential]"
    Draft7Validator.check_schema(result)


async def test_download_masks_invalid_scalar_values_in_schema_maps(
    client, api_app, session, users, tmp_path
) -> None:
    """Invalid scalar members in schema maps are redacted in streamed trajectories."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {
        "refresh_token": "saved-composite-token",
        "account": "acct-1",
        "email": "someone@example.com",
    }
    credential = json.dumps(saved_login)
    span = len(json.dumps(saved_login, separators=(",", ":")))
    parameters = {"type": "object"}
    for keyword in ("$defs", "dependencies", "dependentRequired", "properties"):
        parameters[keyword] = {**saved_login, "padding": "x" * (span + 500)}
    parameters["$defs"]["always"] = True
    parameters["dependencies"]["always"] = False
    parameters["dependentRequired"]["request"] = ["allowed"]
    parameters["properties"]["enabled"] = True

    task = await _task(
        session, name="invalid-schema-maps", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {"type": "function", "function": {"name": "invalid", "parameters": parameters}}
    ]
    trajectory.write_text(json.dumps(document))

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()["agent"]["tool_definitions"][0]["function"]["parameters"]
    for keyword in ("$defs", "dependencies", "dependentRequired", "properties"):
        assert result[keyword]["refresh_token"] != saved_login["refresh_token"]
        assert result[keyword]["account"] == "[redacted:credential]"
        assert result[keyword]["email"] == "[redacted:credential]"
        assert result[keyword]["padding"] == "[redacted:credential]"
    assert result["$defs"]["always"] is True
    assert result["dependencies"]["always"] is False
    assert result["dependentRequired"]["request"] == ["allowed"]
    assert result["properties"]["enabled"] is True


async def test_download_keeps_over_span_schema_value_arrays_and_masks_enum_objects(
    client, api_app, session, users, tmp_path
) -> None:
    """A schema keeps over-span value arrays and masks credentials in array data."""
    from jsonschema import Draft202012Validator

    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {"refresh_token": "x", "account": "acct-1", "email": "s@x"}
    span = len(json.dumps(saved_login, separators=(",", ":")))
    credential = json.dumps(saved_login)
    examples = [saved_login, *[f"example_{index:03d}" for index in range(16)]]
    task = await _task(
        session, name="long-schema-value-arrays", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    schema = {
        "type": ["null", "boolean", "object", "array", "number", "integer", "string"],
        "required": [
            "property_name_0001",
            "property_name_0002",
            "property_name_0003",
            "property_name_0004",
        ],
        "enum": [
            saved_login,
            {
                "properties": {"saved": {"default": saved_login}},
                "padding": "x" * (span + 50),
            },
            "x" * (span + 50),
        ],
        "examples": examples,
    }
    document["agent"]["tool_definitions"] = [
        {"type": "function", "name": "direct", "parameters": schema},
        {
            "type": "function",
            "function": {"name": "wrapped", "parameters": schema},
        },
    ]
    trajectory.write_text(json.dumps(document))
    expected_document = json.loads(trajectory.read_text())
    for definition in expected_document["agent"]["tool_definitions"]:
        parameters = (
            definition.get("parameters") or definition["function"]["parameters"]
        )
        parameters["enum"] = [
            "[redacted:credential]",
            "[redacted:credential]",
            "x" * (span + 50),
        ]
        parameters["examples"] = ["[redacted:credential]", *examples[1:]]

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result == expected_document
    for definition in result["agent"]["tool_definitions"]:
        parameters = (
            definition.get("parameters") or definition["function"]["parameters"]
        )
        Draft202012Validator.check_schema(parameters)


async def test_download_masks_credentials_in_over_span_property_schemas(
    client, api_app, session, users, tmp_path
) -> None:
    """Over-span property schemas fail closed without exposing saved credentials."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    saved_login = {"refresh_token": "x", "account": "acct-1", "email": "s@x"}
    span = len(json.dumps(saved_login, separators=(",", ":")))
    credential = json.dumps(saved_login)
    task = await _task(
        session,
        name="over-span-property-schema-credential",
        visibility=TaskVisibility.PRIVATE,
    )
    trial = await _run(session, tmp_path, task=task)
    await record_job_log_redaction_context(
        session, api_app.state.services.secrets, trial.job_id, [credential]
    )
    await session.commit()
    trajectory = (
        Path(str(trial.trial_uri).removeprefix("file://")) / "agent" / "trajectory.json"
    )
    document = json.loads(trajectory.read_text())
    document["agent"]["tool_definitions"] = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "early_credential_schema": {
                            **saved_login,
                            "padding": "x" * (span + 50),
                        },
                        "late_credential_schema": {
                            "description": "x" * (span + 50),
                            **saved_login,
                        },
                    },
                },
            },
        }
    ]
    trajectory.write_text(json.dumps(document))
    expected_document = json.loads(trajectory.read_text())
    parameters = expected_document["agent"]["tool_definitions"][0]["function"][
        "parameters"
    ]
    parameters["properties"] = {
        "early_credential_schema": "[redacted:credential]",
        "late_credential_schema": {
            "description": "x" * (span + 50),
            "refresh_token": "[redacted:credential]",
            "account": "[redacted:credential]",
            "email": "[redacted:credential]",
        },
    }

    response = await client.get(
        f"/trials/{trial.trial_id}/artifacts/agent/trajectory.json/download",
        headers=as_user(RUNNER),
    )

    assert response.status_code == 200, response.text
    assert "acct-1" not in response.text
    assert "s@x" not in response.text
    assert response.json() == expected_document
