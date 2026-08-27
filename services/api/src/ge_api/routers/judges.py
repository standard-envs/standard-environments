"""Judge model catalogs, queried live where the source supports it.

Principal ruling, 2026-08-27: "i want the list.. query the models and then
use that." Frozen judge-model lists rot (the reviewed ``gpt-5.2`` became an
account-side 400 while the account's real catalog had moved to gpt-5.6-*),
so each judge source is enumerated the way that source actually supports:

- ``codex``: ``codex debug models`` renders the account's raw catalog as
  JSON. Run on the API host with a bounded timeout and cached briefly --
  the same freshness idea as the credential-derived OpenRouter catalog.
- ``agy``: the measured ``agy models`` enumeration shipped in
  ``ge_core.harbor.agy_models`` (per-slug efforts included).
- ``claude-code``: the probed CLI ids/aliases from the shared registry
  (the claude CLI has no enumeration surface).
- ``openrouter``: not served here -- the client already holds the live
  credential-derived catalog on the agent roster and must reuse it.

No fixtures and no fallbacks: a source that cannot be enumerated right now
reports ``unavailable`` with the reason, never a stale pretend-list.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass

from fastapi import APIRouter
from pydantic import BaseModel

from ge_api.deps import CurrentUser
from ge_core.harbor.agy_models import AGY_MODELS
from ge_core.models.job_env import JUDGE_MODEL_VALUES, is_codex_judge_model

router = APIRouter(prefix="/judges", tags=["judges"])

_CODEX_TIMEOUT_SECONDS = 15
_CODEX_CACHE_TTL_SECONDS = 300
#: Failures cache briefly: long enough that a broken CLI isn't hammered on
#: every request, short enough that one transient timeout doesn't hide the
#: whole codex catalog for five minutes after recovery (Devin, PR 101).
_CODEX_FAILURE_TTL_SECONDS = 15
_CODEX_MAX_OUTPUT_BYTES = 4 * 1024 * 1024


class JudgeModelRead(BaseModel):
    slug: str
    efforts: list[str] = []


class JudgeSourceRead(BaseModel):
    id: str
    state: str  # "live" | "static" | "unavailable"
    reason: str | None = None
    models: list[JudgeModelRead] = []


class JudgeCatalogRead(BaseModel):
    sources: list[JudgeSourceRead]


@dataclass
class _CodexCache:
    at: float
    result: JudgeSourceRead


_codex_cache: _CodexCache | None = None
_codex_flight = asyncio.Lock()


async def _codex_source() -> JudgeSourceRead:
    """Enumerate the codex account catalog via the CLI, briefly cached.

    Single-flight: concurrent cold-cache requests would each spawn their own
    subprocess (Devin, PR 101); the lock makes followers reuse the leader's
    result via the recheck below.
    """
    global _codex_cache
    async with _codex_flight:
        now = time.monotonic()
        if _codex_cache is not None:
            ttl = (
                _CODEX_CACHE_TTL_SECONDS
                if _codex_cache.result.state == "live"
                else _CODEX_FAILURE_TTL_SECONDS
            )
            if now - _codex_cache.at < ttl:
                return _codex_cache.result
        return await _codex_enumerate()


async def _codex_enumerate() -> JudgeSourceRead:
    global _codex_cache
    try:
        proc = await asyncio.create_subprocess_exec(
            "codex",
            "debug",
            "models",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_CODEX_TIMEOUT_SECONDS
            )
        except TimeoutError:
            # wait_for cancels the wait, not the child -- without a kill the
            # codex process outlives every timed-out request (Devin, PR 99).
            proc.kill()
            await proc.communicate()
            raise
        if proc.returncode != 0 or len(stdout) > _CODEX_MAX_OUTPUT_BYTES:
            # stderr may carry account identifiers; report the class, not
            # the text.
            raise RuntimeError(
                f"codex debug models exited {proc.returncode}"
                if proc.returncode != 0
                else "codex debug models output exceeded the size bound"
            )
        payload = json.loads(stdout)
        models = [
            JudgeModelRead(
                slug=model["slug"],
                efforts=[
                    level["effort"]
                    for level in model.get("supported_reasoning_levels", [])
                    if isinstance(level, dict) and "effort" in level
                ],
            )
            for model in payload.get("models", [])
            # Hidden slugs are internal (codex-auto-review, gpt-reserve);
            # offering them as judges would fail at the provider.
            if model.get("visibility") == "list"
            # The shape gate the selector registry will apply anyway --
            # never offer a slug the submit path must refuse.
            and is_codex_judge_model(str(model.get("slug", "")))
        ]
        result = JudgeSourceRead(id="codex", state="live", models=models)
    except FileNotFoundError:
        result = JudgeSourceRead(
            id="codex",
            state="unavailable",
            reason="codex CLI is not installed on the API host",
        )
    except (TimeoutError, RuntimeError, json.JSONDecodeError, KeyError) as exc:
        result = JudgeSourceRead(
            id="codex", state="unavailable", reason=type(exc).__name__
        )
    # Stamp AFTER the query so the TTL measures result age, not age plus
    # however long the CLI took to answer.
    _codex_cache = _CodexCache(at=time.monotonic(), result=result)
    return result


@router.get(
    "/models",
    response_model=JudgeCatalogRead,
    summary="Judge model catalogs, live where the source supports enumeration",
)
async def judge_model_catalogs(principal: CurrentUser) -> JudgeCatalogRead:
    del principal  # any signed-in identity may read the catalogs
    codex = await _codex_source()
    agy = JudgeSourceRead(
        id="agy",
        state="static",
        models=[
            JudgeModelRead(slug=model.slug, efforts=sorted(model.efforts))
            for model in AGY_MODELS
        ],
    )
    claude = JudgeSourceRead(
        id="claude-code",
        state="static",
        models=[
            JudgeModelRead(slug=slug)
            for slug in sorted(JUDGE_MODEL_VALUES["claude-code"])
        ],
    )
    return JudgeCatalogRead(sources=[codex, agy, claude])
