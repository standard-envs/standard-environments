"""Reading a task's rubrics and graders to route the saved key bound as its judge."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from ge_api.db.tables import UserCredential
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.bundle import open_bundle, task_reference_digest
from ge_core.models.credential import (
    CredentialKind,
    CredentialNotMaterialisable,
    env_for,
)
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import TooLarge
from ge_core.task_judge import (
    GRADER_GLOBS,
    JUDGE_SELECTOR,
    RUBRIC_GLOBS,
    UnroutableTaskJudge,
    grader_script_key_read,
    pick_judge_env,
    rubric_judge_names,
    task_default_judge_selector,
)

_CANNOT = "a saved key cannot judge this task: "


async def _read(
    storage: ObjectStorage,
    raw: str,
    globs: tuple[str, ...],
    held: int = 0,
    skip_over_cap: bool = False,
) -> dict[str, bytes]:
    """The files of task *raw* matching *globs* under the bundle's read budget, with
    *held* bytes already read; *skip_over_cap* leaves a file over its cap out."""
    digest = task_reference_digest(raw)
    if digest is None:
        raise UnroutableTaskJudge(
            f"{_CANNOT}it is not a stored bundle, so its graders cannot be read"
        )
    try:
        # Passing `expand` puts the read under the bundle's aggregate budget.
        async with open_bundle(
            storage,
            digest,
            globs,
            expand=lambda _files: set(),
            held_bytes=held,
            skip_over_cap=skip_over_cap,
        ) as opened:
            return dict(opened.files)
    except TooLarge as exc:
        raise UnroutableTaskJudge(
            f"{_CANNOT}{exc}, so its graders cannot be checked for key reads"
        ) from exc


def proxy_judge(
    names: list[str | None], credential: UserCredential, effort: str | None = None
) -> dict[str, str]:
    """Select the matching CLI for a queued or rubric judge on one listed model."""
    named = {name for name in names if name}
    if not named:
        return {}
    if len(named) == 1 and None not in names:
        (judge,) = named
        for row in MODEL_PROVIDERS.values():
            if not row.harness or row.credential_provider != credential.provider:
                continue
            model = judge.removeprefix(f"{credential.provider.value}/").removeprefix(
                f"{row.harness}/"
            )
            if model not in (credential.proxy_models or ()):
                continue
            env = pick_judge_env(
                row.harness,
                model,
                effort,
                credential_kind=credential.kind,
                credential_provider=credential.provider.value,
                through_gateway=False,
            )
            if env:
                return env
    raise UnroutableTaskJudge(_CANNOT + "select a CLI judge and model from this proxy")


async def task_default_judge_for(
    storage: ObjectStorage, job_config: Mapping[str, Any], credential: UserCredential
) -> dict[str, str]:
    """Resolve a rubric's judge to native CLI settings or an own-key selector."""
    tasks = [
        raw
        for entry in job_config.get("tasks") or []
        if isinstance(entry, dict) and (raw := entry.get("path"))
    ]
    names: list[str | None] = []
    held: dict[str, int] = {}
    # Review finding shown invalid: the script pass reopens the bundle, and so reparses
    # its manifest, only for a saved key landing in a variable; no measured delay asks
    # for a shared parse (Code rule 12).
    for raw in tasks:
        files = await _read(storage, raw, RUBRIC_GLOBS)
        held[raw] = sum(map(len, files.values()))
        names.extend(await asyncio.to_thread(rubric_judge_names, files))
        del files  # a view is freed before the next read starts, so two never overlap
    if credential.kind is CredentialKind.API_PROXY:
        return proxy_judge(names, credential)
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
            # No judge drops the key: a script over its cap is left out, others scanned.
            files = await _read(
                storage, raw, GRADER_GLOBS, held[raw], skip_over_cap=selector is None
            )
        except UnroutableTaskJudge:
            if selector is not None:
                raise
            continue  # a task past the view budget on that path reads none
        if read := await asyncio.to_thread(grader_script_key_read, files, key_names):
            raise UnroutableTaskJudge(
                f"the grader script {read[0]} reads {read[1]} itself, and a "
                "saved key never reaches task code, so this task cannot be "
                "graded on a saved judge key"
            )
        del files
    return {JUDGE_SELECTOR: selector} if selector else {}
