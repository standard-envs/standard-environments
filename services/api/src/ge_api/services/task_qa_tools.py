"""Evidence tools scoped to immutable conversation turns, with retained citations."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Analysis, JobSubmission, Trial
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.plugin_inputs import RunReads
from ge_api.services.analyses import (
    may_read_analysis_file,
    read_analysis_file,
    read_analysis_tree,
)
from ge_api.services.task_qa import (
    authorize_context,
    digest,
    record_evidence,
    selected_context,
)
from ge_api.services.task_tree import read_manifest_file, read_visible_task_manifest
from ge_api.services.trial_artifacts import (
    list_run_files,
    open_run_file_download,
    resolve_trial_artifacts,
)
from ge_core.ports.identity import Principal

MAX_EVIDENCE_BYTES = 32 * 1024 * 1024
PAGE_SIZE = 100


@dataclass
class QaTools:
    """A short-lived tool dispatcher using the turn owner's existing read services."""

    db: AsyncSession
    principal: Principal
    conversation: TaskQaSession
    turn: TaskQaTurn
    reads: RunReads

    async def job_ids(self) -> list[UUID]:
        """Only the explicit run selection supplies historical executions."""
        return sorted(
            {UUID(value) for value in self.turn.context.get("job_ids", [])}
            | {
                UUID(value)
                for values in self.turn.context.get("jobs_by_group", {}).values()
                for value in values
            }
        )

    async def task_ids(self) -> set[UUID]:
        """Selected tasks plus the immutable task versions executed by selected runs."""
        explicit = {UUID(value) for value in self.turn.context.get("task_ids", [])}
        jobs = await self.job_ids()
        return explicit | set(
            await self.db.scalars(
                sa.select(JobSubmission.task_id).where(
                    JobSubmission.job_id.in_(jobs), JobSubmission.task_id.is_not(None)
                )
            )
        )

    async def cite(self, source: dict[str, Any]) -> dict[str, Any]:
        """Record each exact source read once, separate from available inventory."""
        return record_evidence(self.turn, source)

    async def call(self, name: str, args: dict[str, Any]) -> Any:
        """Authorize again and dispatch only the registered evidence operations."""
        await authorize_context(
            self.db, self.principal, self.conversation.benchmark_id, self.turn.context
        )
        handlers = {
            "context": self.context,
            "run": self.run,
            "trials": self.trials,
            "task_files": self.task_files,
            "task_file": self.task_file,
            "analysis_files": self.analysis_files,
            "analysis_file": self.analysis_file,
            "trial_files": self.trial_files,
            "trial_file": self.trial_file,
        }
        handler = handlers.get(name)
        if handler is None:
            raise HTTPException(422, f"Unknown evidence tool: {name}")
        return jsonable_encoder(await handler(args))

    async def context(self, args: dict[str, Any]) -> dict[str, Any]:
        """The active scope is the user's selection, never inferred global access."""
        return {
            "context_revision": self.turn.context_revision,
            **selected_context(self.turn.context),
            "available_task_ids": sorted(map(str, await self.task_ids())),
        }

    async def run(self, args: dict[str, Any]) -> Any:
        """Return the existing run projection, including recorded configuration."""
        group = str(UUID(args["group_id"]))
        if group not in self.turn.context.get("group_ids", []):
            raise HTTPException(404, "Run is outside this turn's selection")
        result = self.turn.context["group_snapshots"][group]
        return {
            "run": result,
            "source": await self.cite(
                {
                    "group_id": group,
                    "url": (
                        f"/benchmarks/custom/{result['custom_benchmark_id']}"
                        f"?view=runs&group={group}"
                    ),
                }
            ),
        }

    async def trials(self, args: dict[str, Any]) -> dict[str, Any]:
        """Page through recorded outcomes without interpreting missing
        scores as zero."""
        from ge_api.routers.trials import get_trial

        offset = max(0, int(args.get("offset", 0)))
        ids = list(
            await self.db.scalars(
                sa.select(Trial.trial_id)
                .where(Trial.job_id.in_(await self.job_ids()))
                .order_by(Trial.trial_id)
                .offset(offset)
                .limit(PAGE_SIZE + 1)
            )
        )
        rows = [
            await get_trial(self.principal, self.db, self.reads.services, trial_id)
            for trial_id in ids[:PAGE_SIZE]
        ]
        return {
            "items": rows,
            "next_offset": offset + PAGE_SIZE if len(ids) > PAGE_SIZE else None,
        }

    async def task_files(self, args: dict[str, Any]) -> Any:
        """List task files so multi-step prompts and rubrics remain discoverable."""
        entries = await self._task_entries(UUID(args["task_id"]))
        offset = max(0, int(args.get("offset", 0)))
        return {
            "items": [asdict(entry) for entry in entries[offset : offset + PAGE_SIZE]],
            "next_offset": offset + PAGE_SIZE
            if len(entries) > offset + PAGE_SIZE
            else None,
        }

    async def _task_entries(self, task_id: UUID) -> Any:
        """Resolve only task versions attached to this turn."""
        if task_id not in await self.task_ids():
            raise HTTPException(404, "Task is outside this turn's selection")
        return await read_visible_task_manifest(
            self.db, self.reads.services.storage, self.principal, task_id
        )

    async def task_file(self, args: dict[str, Any]) -> Any:
        """Read a task file with its immutable digest and an explicit text window."""
        task_id = UUID(args["task_id"])
        value = await read_manifest_file(
            self.reads.services.storage, await self._task_entries(task_id), args["path"]
        )
        source = await self.cite(
            {
                "task_id": str(task_id),
                "path": value.path,
                "digest": value.digest,
                "url": f"/tasks/{task_id}/inspect?file={quote(value.path, safe='')}",
            }
        )
        return self._window(value.content, args, source)

    async def _analysis(self, args: dict[str, Any]) -> Analysis:
        """Resolve only an explicitly attached report at its frozen manifest."""
        analysis_id = str(UUID(args["analysis_id"]))
        if analysis_id not in self.turn.context.get("analysis_ids", []):
            raise HTTPException(404, "Analysis is outside this turn's selection")
        row = await self.db.get(Analysis, UUID(analysis_id))
        if row is None or row.manifest_digest != self.turn.context[
            "analysis_manifests"
        ].get(analysis_id):
            raise HTTPException(409, "Analysis evidence changed")
        return row

    async def analysis_files(self, args: dict[str, Any]) -> Any:
        """List report artifacts separately from their underlying trial files."""
        row = await self._analysis(args)
        entries = await read_analysis_tree(self.reads.services.storage, row)
        return [
            asdict(entry)
            for entry in entries
            if may_read_analysis_file(row, self.principal, entry.path)
        ]

    async def analysis_file(self, args: dict[str, Any]) -> Any:
        """Read the exact report artifact and retain its content identity."""
        row = await self._analysis(args)
        if not may_read_analysis_file(row, self.principal, args["path"]):
            raise HTTPException(404, "Analysis file is unavailable")
        value = await read_analysis_file(self.reads.services.storage, row, args["path"])
        source = await self.cite(
            {
                "analysis_id": str(row.analysis_id),
                "manifest_digest": row.manifest_digest,
                "path": value.path,
                "digest": value.digest,
                "url": f"/benchmarks/analyses/{row.analysis_id}",
            }
        )
        return self._window(value.content, args, source)

    async def _trial(self, args: dict[str, Any]) -> Any:
        """Authorize retained artifacts independently of their indexed score rows."""
        trial_id = UUID(args["trial_id"])
        trial = await self.db.get(Trial, trial_id)
        if trial is None or trial.job_id not in await self.job_ids():
            raise HTTPException(404, "Trial is outside this turn's selection")
        resolved = await resolve_trial_artifacts(
            self.db,
            self.principal,
            trial_id,
            storage=self.reads.artifact_storage,
            original_storage=self.reads.original_storage,
            lane_output_storage=self.reads.lane_outputs,
        )
        if resolved is None:
            raise HTTPException(404, "This trial's retained artifacts are unavailable")
        return resolved

    async def trial_files(self, args: dict[str, Any]) -> Any:
        """Directory pagination includes step and child trajectories without
        guessing."""
        resolved = await self._trial(args)
        return await asyncio.to_thread(list_run_files, resolved, args.get("directory"))

    async def trial_file(self, args: dict[str, Any]) -> Any:
        """Read bounded evidence, hashing the exact served bytes before
        selecting steps."""
        resolved = await self._trial(args)
        raw = await asyncio.to_thread(_download, resolved, args["path"])
        source = {
            "trial_id": str(args["trial_id"]),
            "path": args["path"],
            "digest": digest(raw),
            "bytes": len(raw),
            "url": f"/trials/{args['trial_id']}?file={quote(args['path'], safe='')}",
        }
        if "trajectory" in args["path"] and args["path"].endswith(".json"):
            try:
                trajectory = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                return {
                    "source": await self.cite(source),
                    "unavailable": "Malformed trajectory JSON; try other artifacts.",
                }
            if not isinstance(trajectory, dict) or not isinstance(
                trajectory.get("steps"), list
            ):
                return {
                    "source": await self.cite(source),
                    "unavailable": "This is not an ATIF trajectory with a steps array.",
                }
            steps = trajectory["steps"]
            if any(not isinstance(step, dict) for step in steps):
                return {
                    "source": await self.cite(source),
                    "unavailable": "Malformed trajectory steps; try other artifacts.",
                }
            source["session_id"] = trajectory.get("session_id")
            if "step_index" in args:
                index = int(args["step_index"])
                if index < 0 or index >= len(steps):
                    raise HTTPException(422, "Invalid trajectory step index")
                source["step_ids"] = [steps[index].get("step_id")]
                return self._window(
                    json.dumps(steps[index]),
                    {"offset": args.get("text_offset", 0)},
                    await self.cite(source),
                )
            offset = max(0, int(args.get("offset", 0)))
            selected: list[dict[str, Any]] = []
            size = 0
            for index, step in enumerate(steps[offset : offset + 20], offset):
                text = json.dumps(step)
                if size + len(text) > 48000:
                    if not selected:
                        selected.append(
                            {
                                "step_id": step.get("step_id"),
                                "preview": text[:24000],
                                "truncated": True,
                                "read_full_with": {
                                    "step_index": index,
                                    "text_offset": 0,
                                },
                            }
                        )
                    break
                selected.append(step)
                size += len(text)
            end = offset + len(selected)
            source["step_ids"] = [step.get("step_id") for step in selected]
            return {
                "source": await self.cite(source),
                "agent": trajectory.get("agent"),
                "final_metrics": trajectory.get("final_metrics"),
                "steps": selected,
                "next_offset": end if len(steps) > end else None,
            }
        try:
            return self._window(raw.decode("utf-8"), args, await self.cite(source))
        except UnicodeDecodeError:
            return {
                "source": await self.cite(source),
                "unavailable": "Binary artifact; use its original download.",
            }

    @staticmethod
    def _window(
        content: str, args: dict[str, Any], source: dict[str, Any]
    ) -> dict[str, Any]:
        """A text window explicitly reports remaining content and search positions."""
        offset = max(0, int(args.get("offset", 0)))
        query = args.get("search")
        if query:
            found = content.casefold().find(str(query).casefold(), offset)
            if found < 0:
                return {"source": source, "matches": [], "content": ""}
            offset = max(0, found - 1000)
        end = offset + 24000
        return {
            "source": source,
            "content": content[offset:end],
            "offset": offset,
            "next_offset": end if end < len(content) else None,
        }


def _download(resolved: Any, path: str) -> bytes:
    """Bound one evidence read while preserving the original artifact in storage."""
    download = open_run_file_download(resolved, path)
    if download is None:
        raise HTTPException(404, "Artifact is unavailable")
    chunks: list[bytes] = []
    size = 0
    for chunk in download.chunks:
        chunk = chunk.encode() if isinstance(chunk, str) else chunk
        size += len(chunk)
        if size > MAX_EVIDENCE_BYTES:
            raise HTTPException(
                413,
                "Artifact exceeds the 32 MiB read limit; it remains retained",
            )
        chunks.append(chunk)
    return b"".join(chunks)
