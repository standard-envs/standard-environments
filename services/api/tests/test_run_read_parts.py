"""A run row's public read and owner part: what only an owner reads differently, and
every viewer's whole row held to the read before the split."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_runs_surface import (  # noqa: F401 (fixtures)
    ADMIN,
    EXTERNAL_REF,
    NOW,
    RUNNER,
    STRANGER,
    _page,
    _row,
    _run,
    _stats,
    _trial,
    corpus,
    visitors,
)

from ge_api.db.tables import JobEnv
from ge_core.ports.runner import RunStatus


def test_the_owner_only_field_list_is_stated_once() -> None:
    """`RunOwnerPart` is the one list of fields a non-owner reads in another form; a
    visible row is fully public, so adding a field there decides to publish less."""
    from ge_api.services import runs

    assert not hasattr(runs, "REDACTED_FIELDS")
    assert set(runs.RunOwnerPart.model_fields) == {
        "external_ref",
        "env",
        "refused_env_names",
        "refused_env_count",
        "skill_overlay",
        "model_load_settings",
    }


def test_the_overlay_leaves_the_ownership_decision_to_its_caller() -> None:
    """`run_read` decides who owns a run, so the overlay takes no missing owner part
    to pass a non-owner's read through a second time."""
    from ge_api.schemas import RunRead
    from ge_api.services.runs import run_viewer_overlay

    with pytest.raises(TypeError):
        run_viewer_overlay(RunRead.model_construct(), None)  # type: ignore[arg-type]


async def test_only_the_owner_part_reads_differently_for_the_owner(
    client,
    session: AsyncSession,
    users,
    corpus,  # noqa: F811
) -> None:
    """Each `RunOwnerPart` field reaches a stranger withheld or fingerprinted and the
    owner as written, over two rows: shown and refused selectors never share one."""
    from ge_api.db.tables import JobGatewayRoute
    from ge_api.services.runs import RunOwnerPart

    shown = corpus["bench_failed"]
    shown.harbor_job_config = {
        **shown.harbor_job_config,
        "skill_overlay": {
            "overlay_id": "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
            "manifest_digest": "sha256:" + "d" * 64,
            "folders": ["review-security"],
            "label": "unreleased security prompt",
        },
    }
    session.add(
        JobGatewayRoute(
            job_id=shown.job_id,
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{shown.job_id}",
            model="sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66",
            model_load_settings={"llama_extra_args": ("--api-key", "sk-SECRET")},
            protocol="openai_compatible",
            secret_ref=f"secret://gateway/{shown.job_id}",
        )
    )
    refused = await _run(
        session,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        status=RunStatus.FAILED,
        with_env=True,
    )
    # Claude Code's effort beside the codex judge: a reviewed pair the mapping refuses.
    session.add(
        JobEnv(job_id=refused.job_id, name="CLAUDE_CODE_MODEL_EFFORT", value="high")
    )
    await session.commit()

    mine, theirs = await _page(client, RUNNER), await _page(client, STRANGER)
    differs = {
        name
        for run in (shown, refused)
        for name, value in _row(mine, run).items()
        if value != _row(theirs, run)[name]
    }
    # Retry permission is asked per viewer, outside the owner part.
    assert differs - {"can_retry_agent"} == set(RunOwnerPart.model_fields) | {
        "redacted"
    }
    # Each field's value, from what this test wrote: the owner's as written.
    judge = {"REWARDKIT_JUDGE": "codex"}
    written = {"llama_extra_args": ["--api-key", "sk-SECRET"]}
    withheld: dict[str, object] = {
        "external_ref": None,
        "env": {},
        "refused_env_names": [],
        "refused_env_count": 0,
        "skill_overlay": None,
        "model_load_settings": {},
    }
    expected = {
        (shown, RUNNER): {
            "external_ref": EXTERNAL_REF,
            "env": judge,
            "refused_env_names": [],
            "refused_env_count": 0,
            "skill_overlay": shown.harbor_job_config["skill_overlay"],
            "model_load_settings": written,
        },
        # A refused pair hides the whole mapping (`safe_job_env_selectors`).
        (refused, RUNNER): {
            "external_ref": EXTERNAL_REF,
            "env": {},
            "refused_env_names": ["CLAUDE_CODE_MODEL_EFFORT"],
            "refused_env_count": 1,
            "skill_overlay": None,
            "model_load_settings": {},
        },
        (shown, STRANGER): withheld,
        (refused, STRANGER): withheld,
    }
    fingerprint = _row(theirs, shown)["model_load_settings"]
    for (run, who), values in expected.items():
        row = _row(mine if who == RUNNER else theirs, run)
        read = {name: row[name] for name in RunOwnerPart.model_fields}
        if (run, who) == (shown, STRANGER):
            read["model_load_settings"] = {}
        assert (read, row["redacted"]) == (values, who != RUNNER), (run.job_id, who)
    # A stranger reads the argument list as one fingerprint, never its text.
    assert set(fingerprint) == {"llama_extra_args"}
    assert isinstance(fingerprint["llama_extra_args"], str)
    assert fingerprint != written and "sk-SECRET" not in str(fingerprint)


#: Every viewer's `/runs` rows as the code before the read split served them, ids and
#: times masked by `_normalized`; a change to any field of any row fails here.
PAYLOADS = Path(__file__).parent / "fixtures" / "run_read_payloads.json"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})?")


def _numbered(text: str) -> str:
    """*text* with each distinct id replaced by its order of first use."""
    ids: dict[str, str] = {}
    return _UUID.sub(lambda m: ids.setdefault(m.group(), f"<id{len(ids)}>"), text)


def _normalized(page: dict) -> list[str]:
    """Each row as canonical JSON with its ids numbered and times masked, sorted, so
    rows compare whatever ids and tie order a corpus run drew."""
    return sorted(
        _numbered(_TIME.sub("<time>", json.dumps(item, sort_keys=True)))
        for item in page["items"]
    )


async def test_every_viewer_reads_each_whole_row_as_before_the_read_split(
    client,
    session,
    corpus,  # noqa: F811
    visitors,  # noqa: F811
) -> None:
    """A visitor, a member, the submitter and an admin each read every field of every
    row exactly as `run_read` served it before its public and owner parts split."""
    shown = await _run(
        session,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        status=RunStatus.SUCCEEDED,
        submitted_at=NOW - timedelta(minutes=30),
    )
    await _stats(session, shown, cost_usd=0.9)
    trial = await _trial(
        session,
        job=shown,
        task=corpus["benchmark_task"],
        submitted_by=RUNNER,
        rewards={"reward": 0.5},
    )
    trial.finished_at = NOW
    trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    await session.flush()

    visitor = await client.get("/runs")
    assert visitor.status_code == 200, visitor.text
    pages = {
        "visitor": visitor.json(),
        **{who: await _page(client, who) for who in (STRANGER, RUNNER, ADMIN)},
    }

    read = {who: _normalized(page) for who, page in pages.items()}
    assert all(read.values()), "every viewer reads at least one row"
    assert read == json.loads(PAYLOADS.read_text())
