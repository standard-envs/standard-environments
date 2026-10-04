"""Generation-fenced rolling build allowances survive controller crashes."""

from __future__ import annotations

import time
from typing import Any

from ge_core.config import RunnerCloudBuildSettings
from ge_core.runner_publications import RunnerPublicationConfigurationError

from .runner_build_identity import TERMINAL, matches
from .runner_cloud_build import BuildIntentConflict

LEDGER_NAME = "runner-build-admission/admission.json"
WINDOW_SECONDS = 24 * 60 * 60


async def claim_build_budget(
    client: Any,
    config: RunnerCloudBuildSettings,
    repository: str,
    permit: str,
    *,
    now: float | None = None,
) -> None:
    """Charge one exact build intent before source upload or paid execution."""
    current = time.time() if now is None else now
    for _ in range(16):
        ledger = await client.load_intent(LEDGER_NAME)
        data = ledger.data if ledger else {"version": 1, "active": None, "entries": []}
        if data.get("version") != 1 or not isinstance(data.get("entries"), list):
            raise RunnerPublicationConfigurationError(
                "runner build admission ledger is invalid"
            )
        active = data.get("active")
        if active is not None and active != permit:
            previous = await client.load_intent(
                f"runner-builds/{active.split('/')[0]}/intent.json"
            )
            if (
                previous is not None
                and previous.data.get("phase") == "preparation-failed"
                and previous.data.get("terminal") == "PREPARATION_FAILED"
                and str(previous.data.get("sequence")) == active.rsplit("/", 1)[-1]
                and previous.data.get("project") == config.project
                and previous.data.get("location") == config.location
                and not previous.data.get("build_id")
            ):
                latest = await client.load_intent(
                    f"runner-builds/{active.split('/')[0]}/intent.json"
                )
                if latest is not None and latest.generation == previous.generation:
                    await complete_build_budget(
                        client, active, generation=ledger.generation
                    )
                    continue
            build_id = previous.data.get("build_id") if previous is not None else None
            if (
                previous is not None
                and previous.data.get("phase") == "submitting"
                and not build_id
                and str(previous.data.get("sequence")) == active.rsplit("/", 1)[-1]
                and previous.data.get("project") == config.project
                and previous.data.get("location") == config.location
            ):
                candidates = await client.find(previous.data["tag"])
                if len(candidates) == 1 and matches(
                    candidates[0], previous.data["config"]
                ):
                    build_id = candidates[0].get("id")
                # Review counterevidence: queueTtl/timeout start on provider
                # createTime/startTime; elapsed controller time plus an empty
                # lookup proves no terminal status for an uncertain submission.
            if (
                previous is not None
                and build_id
                and previous.data.get("project") == config.project
                and previous.data.get("location") == config.location
            ):
                build = await client.get(build_id)
                expected_name = (
                    f"projects/{config.project}/locations/{config.location}/builds/"
                    + build_id
                )
                latest = await client.load_intent(
                    f"runner-builds/{active.split('/')[0]}/intent.json"
                )
                if (
                    latest is not None
                    and latest.generation == previous.generation
                    and build.get("id") == build_id
                    and build.get("name", expected_name) == expected_name
                    and build.get("projectId", config.project) == config.project
                    and matches(build, previous.data["config"])
                    and build.get("status") in TERMINAL
                ):
                    await complete_build_budget(
                        client, active, generation=ledger.generation
                    )
                    continue
            raise RuntimeError("runner build admission global slot is occupied")
        entries = [
            entry
            for entry in data["entries"]
            if entry["charged_at"] > current - WINDOW_SECONDS
            or entry["permit"] == active
        ]
        existing = next((entry for entry in entries if entry["permit"] == permit), None)
        if existing and existing["repository"] != repository:
            raise RunnerPublicationConfigurationError(
                "runner build admission permit is foreign"
            )
        if existing is None:
            own = [entry for entry in entries if entry["repository"] == repository]
            if (
                config.max_builds_per_day is not None
                and len(own) >= config.max_builds_per_day
            ) or (
                config.max_reserved_runtime_seconds_per_day is not None
                and sum(entry["runtime_seconds"] for entry in own)
                + config.timeout_seconds
                > config.max_reserved_runtime_seconds_per_day
            ):
                raise RunnerPublicationConfigurationError(
                    "runner build admission rolling runtime allowance is exhausted"
                )
            entries.append(
                {
                    "permit": permit,
                    "repository": repository,
                    "charged_at": current,
                    "runtime_seconds": config.timeout_seconds,
                }
            )
        try:
            await client.save_intent(
                LEDGER_NAME,
                {"version": 1, "active": permit, "entries": entries},
                ledger.generation if ledger else 0,
            )
            return
        except BuildIntentConflict:
            continue
    raise RuntimeError("runner build admission ledger remained contended")


async def complete_build_budget(
    client: Any, permit: str, *, generation: int | None = None
) -> None:
    """Release the slot after terminal execution or a fenced unsubmitted intent."""
    for _ in range(16):
        ledger = await client.load_intent(LEDGER_NAME)
        if (
            ledger is None
            or ledger.data.get("active") != permit
            or (generation is not None and ledger.generation != generation)
        ):
            return
        try:
            await client.save_intent(
                LEDGER_NAME, {**ledger.data, "active": None}, ledger.generation
            )
            return
        except BuildIntentConflict:
            continue
    raise RuntimeError("runner build admission completion remained contended")
