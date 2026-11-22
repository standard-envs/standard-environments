"""Reading a task's rubrics and graders to route the saved key bound as its judge."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from ge_api.db.tables import UserCredential
from ge_core.bundle import open_bundle, task_reference_digest
from ge_core.models.credential import CredentialNotMaterialisable, env_for
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge
from ge_core.task_judge import (
    GRADER_GLOBS,
    RUBRIC_GLOBS,
    UnroutableTaskJudge,
    grader_script_key_read,
    rubric_judge_names,
    task_default_judge_selector,
)

_CANNOT = "a saved key cannot judge this task: "


async def _read(
    storage: ObjectStorage, raw: str, globs: tuple[str, ...], held: int = 0
) -> dict[str, bytes]:
    """The files of task *raw* matching *globs*, with the *held* bytes already read
    for it, under the bundle's read budget."""
    digest = task_reference_digest(raw)
    if digest is None:
        raise UnroutableTaskJudge(
            f"{_CANNOT}it is not a stored bundle, so its graders cannot be read"
        )
    try:
        # Passing `expand` puts the read under the bundle's aggregate budget.
        async with open_bundle(
            storage, digest, globs, expand=lambda _files: set(), held_bytes=held
        ) as opened:
            return dict(opened.files)
    except TooLarge as exc:
        raise UnroutableTaskJudge(
            f"{_CANNOT}{exc}, so its graders cannot be checked for key reads"
        ) from exc


async def task_default_judge_for(
    storage: ObjectStorage, job_config: Mapping[str, Any], credential: UserCredential
) -> str | None:
    """The own-key route the tasks' rubrics give a saved key (None when no rubric names
    a judge); `UnroutableTaskJudge` when none serves it or a grader reads the key."""
    tasks = [
        raw
        for entry in job_config.get("tasks") or []
        if isinstance(entry, dict) and (raw := entry.get("path"))
    ]
    names: list[str | None] = []
    held: dict[str, int] = {}
    for raw in tasks:
        files = await _read(storage, raw, RUBRIC_GLOBS)
        held[raw] = sum(map(len, files.values()))
        names.extend(await asyncio.to_thread(rubric_judge_names, files))
    selector = task_default_judge_selector(names, credential.provider.value)
    try:
        key_names = env_for(credential.provider, credential.kind, "-").env
    except CredentialNotMaterialisable:  # a gateway-only key lands in no env name
        # Review finding shown invalid: the job-scoped key reaching the verifier is
        # the design of every own-key judge (one frozen model, revoked at job end);
        # this scan refuses scripts that name the raw key's variable, text match only.
        key_names = {}
    # Scripts are read whenever the key lands in a variable, judge routed or not: a
    # script naming it would only fail at grading, after a paid agent run (principal).
    for raw in tasks if key_names else ():
        try:
            files = await _read(storage, raw, GRADER_GLOBS, held[raw])
        except UnroutableTaskJudge:
            if selector is not None:
                raise
            continue  # no judge drops the key, so an unreadable script reads none
        if read := await asyncio.to_thread(grader_script_key_read, files, key_names):
            raise UnroutableTaskJudge(
                f"the grader script {read[0]} reads {read[1]} itself, and a "
                "saved key never reaches task code, so this task cannot be "
                "graded on a saved judge key"
            )
    return selector
