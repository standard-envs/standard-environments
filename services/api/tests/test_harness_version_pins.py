"""Reading a stored pin and freezing a launch's versions go through one helper each."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.harness_releases import (
    HarnessVersionRefused,
    freeze_launch_versions,
    release_digests,
)
from ge_api.services.jobs import (
    JobSubmissionRefused,
    _frozen_harness_versions,
    task_job_config,
)
from ge_api.services.run_groups import RunGroupRefused, execution_snapshot


def _job(kwargs: dict[str, object]) -> SimpleNamespace:
    # The shape task_job_config persists: one agents[] entry per target.
    return SimpleNamespace(
        harbor_job_config={
            "agents": [
                {"name": "codex", "model_name": "openai/gpt-5", "kwargs": kwargs}
            ],
            "n_attempts": 1,
        },
        credentials=[],
        env=[],
        gateway_route=None,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
        sandbox_disk_gib=None,
    )


async def test_completing_an_agy_round_replays_its_pin_without_the_digests(
    session: AsyncSession,
) -> None:
    """The 1.1.28 round from 2026-10-01: digests travel with the pin, never as an
    option, so the replayed launch asks only for `harness_versions`."""
    from ge_api.services.round_completion import _replayed_launch

    job = _job(
        {
            "version": "1.1.28",
            "version_digests": "linux_x64=sha256:" + "0" * 64,
            "max_turns": 12,
        }
    )
    job.harbor_job_config["agents"][0].update(
        name="antigravity-cli", model_name="antigravity/gemini-3.8-flash-high"
    )
    job.model_route = None
    progress = SimpleNamespace(
        configuration=SimpleNamespace(
            harness="antigravity-cli",
            harness_version="1.1.28",
            model_name="gemini-3.8-flash-high",
            reasoning_effort=PROVIDER_DEFAULT,
            agent_options={"max_turns": 12},
        )
    )

    request = await _replayed_launch(session, None, job, progress.configuration)  # type: ignore[arg-type]

    assert request.harness_versions == {"antigravity-cli": "1.1.28"}
    assert request.agent_options == {"max_turns": 12}


def test_a_stored_pin_the_release_row_does_not_admit_is_not_read_as_frozen() -> None:
    config = {"agents": [{"name": "codex", "kwargs": {"version": "0.1.0; curl x"}}]}

    assert _frozen_harness_versions(config) == {}
    ok = {"agents": [{"name": "codex", "kwargs": {"version": "0.156.0"}}]}
    assert _frozen_harness_versions(ok) == {"codex": "0.156.0"}


def test_the_execution_snapshot_refuses_a_pin_the_release_row_does_not_admit() -> None:
    assert execution_snapshot(_job({"version": "0.156.0"})).harness_versions == (
        ("codex", "0.156.0"),
    )
    with pytest.raises(RunGroupRefused, match="harness version"):
        execution_snapshot(_job({"version": "0.1.0; curl x"}))


async def test_a_launch_freezes_its_targets_else_its_agents_and_refuses_as_the_caller(
    session: AsyncSession,
) -> None:
    assert (
        await freeze_launch_versions(
            session,
            targets=["codex"],
            agents=["aider"],
            requested={},
            enabled=False,
            refusal=JobSubmissionRefused,
        )
        == {}
    )
    with pytest.raises(JobSubmissionRefused, match="not enabled"):
        await freeze_launch_versions(
            session,
            targets=[],
            agents=["codex"],
            requested={"codex": "0.156.0"},
            enabled=False,
            refusal=JobSubmissionRefused,
        )
    with pytest.raises(RunGroupRefused, match="does not run"):
        await freeze_launch_versions(
            session,
            targets=["codex"],
            agents=[],
            requested={"claude-code": "2.1.280"},
            enabled=True,
            refusal=RunGroupRefused,
        )


# agy 1.1.28's linux digests, recorded by adapters/github_releases._artifact.
_X64 = "sha256:074ff4f732a750ad727aeed5fc82ed34b1fb72fda2a6ceba6c8e652ffd0a94b0"
_ARM = "sha256:789420d2937393498eb158c4af8321d78c387e31c861db0c79627879509aa8a8"
_AGY_DIGESTS = f"linux_arm64={_ARM},linux_x64={_X64}"


async def _agy_release(session: AsyncSession, version: str, artifact) -> None:
    from datetime import UTC, datetime

    from ge_api.db.tables import HarnessReleaseRow

    now = datetime.now(UTC)
    session.add(
        HarnessReleaseRow(
            harness="antigravity-cli",
            version=version,
            published_at=now,
            source="github",
            first_seen_at=now,
            last_seen_at=now,
            artifact=artifact,
        )
    )
    await session.flush()


async def test_a_pinned_agy_launch_reads_the_digests_its_release_recorded(
    session: AsyncSession,
) -> None:
    await _agy_release(
        session,
        "1.1.28",
        {
            "url": "https://github.com/google-antigravity/antigravity-cli/releases/"
            "download/1.1.28/agy_cli_linux_x64.tar.gz",
            "digest": _X64,
            "member": "antigravity",
            "platform_digests": {"linux_x64": _X64, "linux_arm64": _ARM},
        },
    )

    digests = await release_digests(
        session, {"antigravity-cli": "1.1.28", "codex": "0.156.0"}
    )

    assert digests == {"antigravity-cli": _AGY_DIGESTS}


async def test_an_agy_release_recorded_without_digests_cannot_be_launched(
    session: AsyncSession,
) -> None:
    await _agy_release(session, "1.0.4", None)

    with pytest.raises(HarnessVersionRefused, match="no recorded release digests"):
        await release_digests(session, {"antigravity-cli": "1.0.4"})


def test_the_job_config_carries_the_digests_beside_the_version(tmp_path) -> None:
    """The job config carries the digests beside the version."""
    task = SimpleNamespace(archive_digest="sha256:" + "a" * 64)

    config = task_job_config(
        task,  # type: ignore[arg-type]
        agents=["antigravity-cli"],
        harness_versions={"antigravity-cli": "1.1.28"},
        release_digests={"antigravity-cli": _AGY_DIGESTS},
    )

    assert config["agents"][0]["kwargs"] == {
        "version": "1.1.28",
        "version_digests": _AGY_DIGESTS,
    }


def test_a_retry_snapshot_keeps_the_digests_out_of_the_replayed_options() -> None:
    job = _job({"version": "1.1.28", "version_digests": _AGY_DIGESTS})
    job.harbor_job_config["agents"][0]["name"] = "antigravity-cli"

    snapshot = execution_snapshot(job)

    assert snapshot.harness_versions == (("antigravity-cli", "1.1.28"),)
    assert snapshot.agent_kwargs == ()


#: What Harbor's OpenHands `--version` printed into `agent_info.version` in production
#: (489 characters): two Python warnings, then the CLI's own line.
OPENHANDS_OUTPUT = (
    "/opt/openhands-venv/lib/python3.13/site-packages/fastmcp/server/auth/providers/"
    "jwt.py:10: AuthlibDeprecationWarning: authlib.jose module is deprecated, please "
    "use joserfc instead.\nIt will be compatible before version 2.0.0.\n  from "
    "authlib.jose import JsonWebKey, JsonWebToken\n/opt/openhands-venv/lib/python3.13/"
    "site-packages/litellm/llms/custom_httpx/async_client_cleanup.py:66: "
    "DeprecationWarning: There is no current event loop\n  loop = "
    "asyncio.get_event_loop()\nOpenHands version: 0.62.0"
)
#: The same shape from codex: a warning and no version at all.
CODEX_WARNING = (
    "WARNING: proceeding, even though we could not create PATH aliases: Refusing to "
    'create helper binaries under temporary dir "/tmp" '
    '(codex_home: AbsolutePathBuf("/tmp/.codex"))'
)


def _replayed_round(version: str, harness: str = "openhands") -> SimpleNamespace:
    """A round configuration naming *version* as its stored harness version."""
    return SimpleNamespace(
        harness=harness,
        harness_version=version,
        model_name="gpt-6-luna",
        reasoning_effort=PROVIDER_DEFAULT,
        agent_options={},
    )


async def test_a_replay_pins_a_stored_bare_version(session: AsyncSession) -> None:
    """A round stored with a bare version replays pinned to exactly that version, and
    the pin passes the admission `complete_gap` applies before planning."""
    from datetime import UTC, datetime

    from ge_api.db.tables import HarnessReleaseRow
    from ge_api.services.round_completion import (
        RoundCompletionRefused,
        _replayed_launch,
    )

    now = datetime.now(UTC)
    session.add(
        HarnessReleaseRow(
            harness="codex",
            version="0.156.1",
            published_at=now,
            source="npm",
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    await session.flush()
    job = _job({})
    job.harbor_job_config["agents"][0]["model_name"] = "openai/gpt-6-luna"
    job.model_route = None

    request = await _replayed_launch(
        session,
        None,
        job,
        _replayed_round("0.156.1", "codex"),  # type: ignore[arg-type]
    )
    frozen = await freeze_launch_versions(
        session,
        targets=[target.harness for target in request.targets or ()],
        agents=request.agents,
        requested=request.harness_versions,
        enabled=True,
        refusal=RoundCompletionRefused,
    )

    assert request.harness_versions == {"codex": "0.156.1"}
    assert frozen == {"codex": "0.156.1"}


@pytest.mark.parametrize(
    ("stored", "harness", "shown"),
    [
        (OPENHANDS_OUTPUT, "openhands", "OpenHands version: 0.62.0"),
        (CODEX_WARNING, "codex", CODEX_WARNING),
        ("Unknown", "codex", "Unknown"),
    ],
)
async def test_a_replay_refuses_a_stored_version_that_is_not_a_bare_version(
    session: AsyncSession, stored: str, harness: str, shown: str
) -> None:
    """Issue 1569: a stored warning text overran a 64-character pick and made the plan
    500; one that merely contains a version would replay into another round."""
    from ge_api.services.round_completion import (
        RoundCompletionRefused,
        _replayed_launch,
    )

    job = _job({})
    job.model_route = None

    with pytest.raises(
        RoundCompletionRefused, match="not a bare version number"
    ) as refused:
        await _replayed_launch(
            session,
            None,
            job,
            _replayed_round(stored, harness),  # type: ignore[arg-type]
        )
    assert repr(shown) in str(refused.value)


def test_the_evaluation_config_keeps_only_the_version_the_cli_printed() -> None:
    """A trial recorded with captured output shares the round of one recorded bare."""
    from ge_api.services.evaluation_config import evaluation_config
    from ge_core.models.market import CredentialSource

    def projected(version: str):
        """A retained codex trial whose Harbor-recorded version is *version*."""
        return evaluation_config(
            {
                "agent_info": {
                    "name": "codex",
                    "version": version,
                    "model_info": {"provider": "openai", "name": "gpt-6-luna"},
                },
                "config": {"agent": {"model_name": "openai/gpt-6-luna", "kwargs": {}}},
            },
            credential_source=CredentialSource.BYO_OAUTH,
        )

    clean = projected("0.62.0")
    printed = projected(OPENHANDS_OUTPUT)

    assert clean is not None and printed is not None
    assert printed[0]["harness_version"] == "0.62.0"
    assert printed[1] == clean[1]
    assert projected(CODEX_WARNING) is None


async def test_ingest_stores_the_bare_version_and_leaves_harbors_payload_alone(
    client, session, users, tmp_path
) -> None:
    """The agent row, the trial's version and the pin check read the bare version; the
    retained payload stays as Harbor wrote it, so a receipt replay still matches."""
    import sqlalchemy as sa
    from test_reward_details import TRIAL_ID, _ingest_pinned

    from ge_api.db.tables import Agent, Trial

    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="openhands",
        pinned=None,
        reported="0.62.0",
        echoed=OPENHANDS_OUTPUT,
    )

    assert body["agent_version"] == "0.62.0"
    trial = await session.get(Trial, TRIAL_ID)
    assert trial is not None
    assert trial.harbor_payload["agent_info"]["version"] == OPENHANDS_OUTPUT
    assert (
        await session.scalar(
            sa.select(Agent.version).where(Agent.agent_id == trial.agent_id)
        )
        == "0.62.0"
    )


async def test_an_exact_round_offers_accepts_and_pins_only_its_stored_bare_version(
    session: AsyncSession,
) -> None:
    """A bare stored version is shown and accepted; captured text is refused first."""
    from ge_api.services.round_completion import (
        RoundCompletionRefused,
        _launch_configuration,
    )

    def gap_of(configuration: SimpleNamespace) -> SimpleNamespace:
        """An exact-round gap whose progress carries *configuration*."""
        return SimpleNamespace(
            admitted=None, progress=SimpleNamespace(configuration=configuration)
        )

    configuration = _replayed_round("0.62.0")
    for picked in (None, "0.62.0"):
        kept, choices = await _launch_configuration(
            session,
            gap_of(configuration),
            {},
            "",
            picked,  # type: ignore[arg-type]
        )
        assert kept is configuration
        assert choices == ["0.62.0"]
    with pytest.raises(
        RoundCompletionRefused, match=r"keeps its CLI version, \S+ 0\.62\.0$"
    ):
        await _launch_configuration(
            session,
            gap_of(configuration),
            {},
            "",
            "0.61.0",  # type: ignore[arg-type]
        )
    with pytest.raises(RoundCompletionRefused, match="not a bare version number"):
        await _launch_configuration(
            session,
            gap_of(_replayed_round(OPENHANDS_OUTPUT)),
            {},
            "",
            None,  # type: ignore[arg-type]
        )


async def test_a_pinned_trial_with_warning_text_before_its_version_still_matches(
    client, session, users, tmp_path
) -> None:
    """The pin check compares the bare version, not the captured output, so a pinned
    self-reporting CLI that printed a warning first is a match, not unverified."""
    from test_reward_details import _ingest_pinned

    body = await _ingest_pinned(
        client,
        session,
        tmp_path,
        harness="claude-code",
        pinned="2.1.280",
        reported="2.1.280",
        echoed="warning: an update is available\n2.1.280 (Claude Code)",
    )

    assert body["agent_version"] == "2.1.280"
    assert body["agent_version_check"] == "match"
