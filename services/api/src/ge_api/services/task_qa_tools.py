"""Evidence tools scoped to immutable conversation turns, with retained citations."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Analysis, JobSubmission, Trial, TrialRecordFile
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.plugin_inputs import RunReads
from ge_api.services.analyses import (
    analysis_file_page,
    may_read_analysis_file,
    may_read_analysis_metrics,
    read_analysis_file,
)
from ge_api.services.human_review_results import trial_preferences
from ge_api.services.improvement_issues import (
    IssueMissing,
    IssueScope,
    issue_read,
    readable_issue,
    readable_issues,
)
from ge_api.services.task_qa import (
    authorize_context,
    digest,
    record_evidence,
    selected_context,
    task_sources,
)
from ge_api.services.task_tree import (
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeNotFound,
    TaskTreeUnavailable,
    read_manifest,
    read_manifest_file,
)
from ge_api.services.trace_metrics import step_outline
from ge_api.services.trial_artifacts import (
    RunCredentialsUnmaskable,
    list_run_files,
    open_run_file_download,
    resolve_trial_artifacts,
)
from ge_api.services.trial_projection import load_trial_detail
from ge_api.services.trial_records import (
    SEARCH_LEAD_CHARS,
    TEXT_WINDOW_CHARS,
    recorded_file,
    recorded_outline,
    recorded_steps,
    recorded_window,
)
from ge_api.services.visibility import trial_visible_to
from ge_core.conversation_tools import OPERATIONS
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
        operation = OPERATIONS.get(name)
        if operation is None or operation.handler != "evidence":
            raise HTTPException(422, f"Unknown evidence tool: {name}")
        handler = getattr(self, name)
        try:
            return jsonable_encoder(await handler(args))
        except (TaskTreeNotFound, TaskFileNotFound) as exc:
            raise HTTPException(404, str(exc)) from exc
        except TaskFileUnsupported as exc:
            raise HTTPException(415, str(exc)) from exc
        except TaskFileTooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        except TaskTreeUnavailable as exc:
            raise HTTPException(409, str(exc)) from exc

    async def context(self, args: dict[str, Any]) -> dict[str, Any]:
        """The active scope is the user's selection, never inferred global access."""
        return {
            "context_revision": self.turn.context_revision,
            **selected_context(self.turn.context),
            "available_task_ids": sorted(map(str, await self.task_ids())),
            "task_sources": await task_sources(
                self.db, self.principal, self.turn.context
            ),
        }

    async def refinements(self, args: dict[str, Any]) -> Any:
        """List this conversation's private skill refinement attempts."""
        from ge_api.db.tables.skill_refinements import SkillRefinement
        from ge_api.services.skill_refinement import (
            authorized_refinement,
            owned_refinement,
        )

        ids = list(
            await self.db.scalars(
                sa.select(SkillRefinement.refinement_id)
                .where(SkillRefinement.session_id == self.conversation.session_id)
                .order_by(SkillRefinement.created_at)
                .offset(max(0, int(args.get("offset", 0))))
                .limit(PAGE_SIZE)
            )
        )
        records = []
        for refinement_id in ids:
            try:
                row = await authorized_refinement(
                    self.db, self.principal, refinement_id
                )
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                row = await owned_refinement(self.db, self.principal, refinement_id)
                records.append(
                    {
                        "refinement_id": str(row.refinement_id),
                        "status": row.status,
                        "evidence_unavailable": True,
                    }
                )
                continue
            records.append(
                {
                    "refinement_id": str(row.refinement_id),
                    "objective": row.objective,
                    "status": row.status,
                }
            )
        return records

    async def refinement(self, args: dict[str, Any]) -> Any:
        """Read a retained revision; tools cannot launch, accept or activate it."""
        from ge_api.services.skill_refinement import (
            authorized_refinement,
            detailed_record,
            source_excerpt,
        )

        row = await authorized_refinement(
            self.db, self.principal, UUID(args["refinement_id"])
        )
        if row.session_id != self.conversation.session_id:
            raise HTTPException(404, "Refinement is outside this conversation")
        result = (
            await source_excerpt(self.reads.services.storage, row, args["source_id"])
            if args.get("source_id")
            else await detailed_record(
                self.db, self.reads.services.storage, self.principal, row
            )
        )
        await self.cite(
            {
                "kind": "skill_refinement",
                "refinement_id": str(row.refinement_id),
                "digest": digest(json.dumps(result, sort_keys=True).encode()),
            }
        )
        return result

    def _issue_scope(self) -> IssueScope | None:
        """This conversation's benchmark as an issue scope; a chat on none has none."""
        benchmark = self.conversation.benchmark_id
        return IssueScope(custom_benchmark_id=benchmark) if benchmark else None

    async def issues(self, args: dict[str, Any]) -> dict[str, Any]:
        """The issues on this benchmark that the turn's owner may read."""
        scope = self._issue_scope()
        views = await readable_issues(self.db, self.principal, scope) if scope else []
        return {"issues": [issue_read(view) for view in views]}

    async def issue(self, args: dict[str, Any]) -> dict[str, Any]:
        """One issue on this benchmark with its verdict trail, cited as read."""
        try:
            view = await readable_issue(self.db, self.principal, UUID(args["issue_id"]))
        except IssueMissing as exc:
            raise HTTPException(404, "Issue is outside this benchmark") from exc
        scope = self._issue_scope()
        if scope is None or view.issue.custom_benchmark_id != scope.custom_benchmark_id:
            raise HTTPException(404, "Issue is outside this benchmark")
        result = jsonable_encoder(issue_read(view))
        source = await self.cite(
            {
                "kind": "improvement_issue",
                "issue_id": str(view.issue.issue_id),
                "digest": digest(json.dumps(result, sort_keys=True).encode()),
            }
        )
        return {"issue": result, "source": source}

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
        offset = max(0, int(args.get("offset", 0)))
        found = (
            await self.db.execute(
                sa.select(Trial.trial_id, Trial.job_id)
                .where(
                    Trial.job_id.in_(await self.job_ids()),
                    trial_visible_to(self.principal),
                    sa.true()
                    if self.turn.context.get("trial_ids") is None
                    else Trial.trial_id.in_(
                        [UUID(value) for value in self.turn.context["trial_ids"]]
                    ),
                )
                .order_by(Trial.trial_id)
                .offset(offset)
                .limit(PAGE_SIZE + 1)
            )
        ).all()
        page = [(trial_id, job_id) for trial_id, job_id in found[:PAGE_SIZE]]
        # One batched read of the page's human preferences, as the trials list does.
        preferences = await trial_preferences(self.db, self.principal, page)
        rows = [
            await load_trial_detail(
                self.db,
                self.principal,
                self.reads.services,
                trial_id,
                preferences=preferences,
                rerun_offer=False,
            )
            for trial_id, _ in page
        ]
        return {
            "items": rows,
            "sources": [
                await self.cite(
                    {
                        "trial_id": str(row.trial_id),
                        "job_id": str(row.job_id) if row.job_id else None,
                        "task_id": str(row.task_id) if row.task_id else None,
                        "digest": digest(
                            json.dumps(
                                row.model_dump(mode="json"), sort_keys=True
                            ).encode()
                        ),
                        "url": f"/trials/{row.trial_id}",
                    }
                )
                for row in rows
            ],
            "next_offset": offset + PAGE_SIZE if len(found) > PAGE_SIZE else None,
        }

    async def task_files(self, args: dict[str, Any]) -> Any:
        """List task files so multi-step prompts and rubrics remain discoverable."""
        source = await self._task_source(args)
        entries = await read_manifest(
            self.reads.services.storage, source["manifest_digest"]
        )
        offset = max(0, int(args.get("offset", 0)))
        return {
            "items": [asdict(entry) for entry in entries[offset : offset + PAGE_SIZE]],
            "task_source": source,
            "next_offset": offset + PAGE_SIZE
            if len(entries) > offset + PAGE_SIZE
            else None,
        }

    async def _task_source(self, args: dict[str, Any]) -> dict[str, Any]:
        """Choose an authorized manifest, refusing ambiguous comparison arms."""
        task_id = str(UUID(args["task_id"]))
        job_id = str(UUID(args["job_id"])) if args.get("job_id") else None
        sources = [
            source
            for source in await task_sources(self.db, self.principal, self.turn.context)
            if source["task_id"] == task_id
            and (job_id is None or source["job_id"] == job_id)
        ]
        if not sources:
            raise HTTPException(404, "Task execution is outside this turn's selection")
        if (
            len(
                {
                    (
                        source["manifest_digest"],
                        source["revision_id"],
                        json.dumps(source.get("skill_overlay"), sort_keys=True),
                        source.get("skill_overlay_unavailable"),
                    )
                    for source in sources
                }
            )
            > 1
        ):
            raise HTTPException(
                422, "Selected executions use different task sources; supply job_id"
            )
        source = {**sources[0], "namespace": args.get("source", "task")}
        if source["namespace"] not in {"task", "skill_overlay"}:
            raise HTTPException(422, "source must be task or skill_overlay")
        overlay = source.get("skill_overlay")
        if source["namespace"] == "skill_overlay":
            if not overlay or source.get("skill_overlay_unavailable"):
                raise HTTPException(
                    404, "The executed skill overlay cannot be resolved exactly"
                )
            source.update(
                task_manifest_digest=source["manifest_digest"],
                manifest_digest=overlay["manifest_digest"],
                overlay_id=overlay["overlay_id"],
            )
        elif overlay or source.get("skill_overlay_unavailable"):
            parts = args.get("path", "").split("/")
            if "skills" in parts or "SKILL.md" in parts:
                raise HTTPException(
                    422,
                    "This execution injects skills; use source=skill_overlay "
                    "and its listed paths",
                )
        if source["manifest_digest"] is None:
            raise HTTPException(404, "The selected task manifest is unavailable")
        return source

    async def task_file(self, args: dict[str, Any]) -> Any:
        """Read a task file with its immutable digest and an explicit text window."""
        task_id = UUID(args["task_id"])
        identity = await self._task_source(args)
        entries = await read_manifest(
            self.reads.services.storage, identity["manifest_digest"]
        )
        value = await read_manifest_file(
            self.reads.services.storage, entries, args["path"]
        )
        source = {
            **identity,
            "task_id": str(task_id),
            "path": value.path,
            "digest": value.digest,
        }
        source_id = digest(json.dumps(source, sort_keys=True).encode()).removeprefix(
            "sha256:"
        )
        source.update(
            source_id=source_id,
            url=(
                f"/task-qa/{self.conversation.session_id}/turns/{self.turn.turn_id}/sources/{source_id}"
                if identity["job_id"] or identity["draft_id"]
                else f"/tasks/{task_id}?view=files&file={quote(value.path, safe='')}"
            ),
        )
        source = await self.cite(source)
        return self.text_window(value.content, args, source)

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
        offset = max(0, int(args.get("offset", 0)))
        page = await analysis_file_page(
            self.db,
            self.reads.services.storage,
            row,
            after=None,
            limit=PAGE_SIZE + 1,
            narrative_only=not may_read_analysis_metrics(row, self.principal),
            offset=offset,
        )
        return {
            "items": [
                {"path": f.path, "digest": f.digest, "size_bytes": f.size_bytes}
                for f in page[:PAGE_SIZE]
            ],
            "next_offset": offset + PAGE_SIZE if len(page) > PAGE_SIZE else None,
        }

    async def analysis_file(self, args: dict[str, Any]) -> Any:
        """Read the exact report artifact and retain its content identity."""
        row = await self._analysis(args)
        if not may_read_analysis_file(row, self.principal, args["path"]):
            raise HTTPException(404, "Analysis file is unavailable")
        value = await read_analysis_file(
            self.db, self.reads.services.storage, row, args["path"]
        )
        source = await self.cite(
            {
                "analysis_id": str(row.analysis_id),
                "manifest_digest": row.manifest_digest,
                "path": value.path,
                "digest": value.digest,
                "url": f"/benchmarks/analyses/{row.analysis_id}",
            }
        )
        return self.text_window(value.content, args, source)

    async def _selected_trial(self, args: dict[str, Any]) -> UUID:
        """The trial this turn may read, refused if it is outside the selection."""
        trial_id = UUID(args["trial_id"])
        trial = await self.db.get(Trial, trial_id)
        selected = self.turn.context.get("trial_ids")
        if (
            trial is None
            or trial.job_id not in await self.job_ids()
            or (selected is not None and str(trial_id) not in selected)
        ):
            raise HTTPException(404, "Trial is outside this turn's selection")
        return trial_id

    async def _trial(self, args: dict[str, Any]) -> Any:
        """Authorize retained artifacts independently of their indexed score rows."""
        trial_id = await self._selected_trial(args)
        try:
            resolved = await resolve_trial_artifacts(
                self.db,
                self.principal,
                trial_id,
                storage=self.reads.artifact_storage,
                original_storage=self.reads.original_storage,
                lane_output_storage=self.reads.lane_outputs,
                secrets=self.reads.services.secrets,
            )
        except RunCredentialsUnmaskable as exc:
            raise HTTPException(503, str(exc)) from exc
        if resolved is None:
            raise HTTPException(404, "This trial's retained artifacts are unavailable")
        return resolved

    async def trial_files(self, args: dict[str, Any]) -> Any:
        """Directory pagination includes step and child trajectories without
        guessing."""
        resolved = await self._trial(args)
        return await asyncio.to_thread(list_run_files, resolved, args.get("directory"))

    async def _retained_file(
        self, args: dict[str, Any]
    ) -> tuple[bytes, dict[str, Any]]:
        """The exact served bytes of one authorized file, with their source identity."""
        resolved = await self._trial(args)
        raw = await asyncio.to_thread(_download, resolved, args["path"])
        return raw, _file_source(args, digest(raw), len(raw))

    async def _recorded(
        self, args: dict[str, Any]
    ) -> tuple[TrialRecordFile, dict[str, Any]] | None:
        """One file's current row and citation, with no storage read; None sends the
        reader to the file, as for a file that reads as another kind than it records."""
        trial_id = await self._selected_trial(args)
        file = await recorded_file(self.db, self.principal, trial_id, args["path"])
        if file is None or (file.kind == "trajectory") != _names_trajectory(
            args["path"]
        ):
            return None
        return file, _file_source(args, file.digest, file.size_bytes)

    async def trial_outline(self, args: dict[str, Any]) -> Any:
        """List a trajectory's steps with no text, so a chat can pick what to read."""
        offset = max(0, int(args.get("offset", 0)))
        recorded = await self._recorded(args)
        if recorded is not None and recorded[0].kind == "trajectory":
            file, source = recorded
            rows = await recorded_outline(self.db, file, offset, PAGE_SIZE)
            return await self._outline(
                file.details or {}, rows, file.step_count or 0, offset, source
            )
        raw, source = await self._retained_file(args)
        trajectory, problem = await asyncio.to_thread(_trajectory, raw)
        if trajectory is None:
            return {"source": await self.cite(source), "unavailable": problem}
        rows = await asyncio.to_thread(step_outline, trajectory, offset, PAGE_SIZE)
        return await self._outline(
            trajectory, rows, len(trajectory["steps"]), offset, source
        )

    async def _outline(
        self,
        document: dict[str, Any],
        rows: list[dict[str, Any]],
        total: int,
        offset: int,
        source: dict[str, Any],
    ) -> dict[str, Any]:
        """One outline page, the same whether rows or a file produced it."""
        source["session_id"] = document.get("session_id")
        source["step_ids"] = [row["step_id"] for row in rows]
        return {
            "source": await self.cite(source),
            "agent": document.get("agent"),
            "final_metrics": document.get("final_metrics"),
            "steps": rows,
            "steps_total": total,
            "next_offset": offset + PAGE_SIZE if total > offset + PAGE_SIZE else None,
        }

    async def trial_file(self, args: dict[str, Any]) -> Any:
        """Read bounded evidence from a file's rows, or from the file, hashing the
        exact served bytes before selecting steps."""
        recorded = await self._recorded(args)
        if recorded is not None:
            file, source = recorded
            if file.kind != "trajectory":
                window = await recorded_window(self.db, file, args)
                return {"source": await self.cite(source), **window}

            async def stored(start: int, limit: int) -> list[dict[str, Any]]:
                """A page of the steps' bodies."""
                rows = await recorded_steps(self.db, file, start, limit)
                return [row.body for row in rows]

            return await self._steps(
                args, file.details or {}, file.step_count or 0, stored, source
            )
        raw, source = await self._retained_file(args)
        if _names_trajectory(args["path"]):
            trajectory, problem = await asyncio.to_thread(_trajectory, raw)
            if trajectory is None:
                return {"source": await self.cite(source), "unavailable": problem}
            steps = trajectory["steps"]

            async def parsed(start: int, limit: int) -> list[dict[str, Any]]:
                """A page of the parsed document's steps."""
                return steps[start : start + limit]

            return await self._steps(args, trajectory, len(steps), parsed, source)
        try:
            return self.text_window(raw.decode("utf-8"), args, await self.cite(source))
        except UnicodeDecodeError:
            return {
                "source": await self.cite(source),
                "unavailable": "Binary artifact; use its original download.",
            }

    async def _steps(
        self,
        args: dict[str, Any],
        document: dict[str, Any],
        total: int,
        read: Callable[[int, int], Awaitable[list[dict[str, Any]]]],
        source: dict[str, Any],
    ) -> dict[str, Any]:
        """One step's text window or a bounded page, whichever store *read* uses."""
        source["session_id"] = document.get("session_id")
        if "step_index" in args:
            index = int(args["step_index"])
            if index < 0 or index >= total:
                raise HTTPException(422, "Invalid trajectory step index")
            step = (await read(index, 1))[0]
            source["step_ids"] = [step.get("step_id")]
            return self.text_window(
                json.dumps(step),
                {"offset": args.get("text_offset", 0)},
                await self.cite(source),
            )
        offset = max(0, int(args.get("offset", 0)))
        selected: list[dict[str, Any]] = []
        size = 0
        for index, step in enumerate(await read(offset, 20), offset):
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
            "agent": document.get("agent"),
            "final_metrics": document.get("final_metrics"),
            "steps": selected,
            "next_offset": end if total > end else None,
        }

    @staticmethod
    def text_window(
        content: str, args: dict[str, Any], source: dict[str, Any]
    ) -> dict[str, Any]:
        """A text window explicitly reports remaining content and search positions."""
        offset = max(0, int(args.get("offset", 0)))
        query = args.get("search")
        if query:
            found = content.casefold().find(str(query).casefold(), offset)
            if found < 0:
                return {"source": source, "matches": [], "content": ""}
            offset = max(0, found - SEARCH_LEAD_CHARS)
        end = offset + TEXT_WINDOW_CHARS
        return {
            "source": source,
            "content": content[offset:end],
            "offset": offset,
            "next_offset": end if end < len(content) else None,
        }


def _names_trajectory(path: str) -> bool:
    """Whether a path is read as a trajectory rather than as text."""
    return "trajectory" in path and path.endswith(".json")


def _file_source(args: dict[str, Any], file_digest: str, size: int) -> dict[str, Any]:
    """What a read of one retained file cites, the same from rows or from the file."""
    return {
        "trial_id": str(args["trial_id"]),
        "path": args["path"],
        "digest": file_digest,
        "bytes": size,
        "url": f"/trials/{args['trial_id']}?file={quote(args['path'], safe='')}",
    }


def _trajectory(raw: bytes) -> tuple[dict[str, Any] | None, str | None]:
    """A parsed ATIF trajectory, or None and why these bytes are not one."""
    try:
        trajectory = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, "Malformed trajectory JSON; try other artifacts."
    if not isinstance(trajectory, dict) or not isinstance(
        trajectory.get("steps"), list
    ):
        return None, "This is not an ATIF trajectory with a steps array."
    if any(not isinstance(step, dict) for step in trajectory["steps"]):
        return None, "Malformed trajectory steps; try other artifacts."
    return trajectory, None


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
