"""Send a session's projected steps in acknowledged workflow batches."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import httpx

from ge_cli import _workflow_state as state
from ge_cli._entry import NOTICES
from ge_cli_core.claude_code_projection import SessionPiece, TracingPeriods
from ge_cli_core.harbor.safe_read import open_confined_bytes
from ge_cli_core.scrubber import Scrubber, scrub_structure

if TYPE_CHECKING:
    from ge_cli._workflow_cli import WorkflowCli


class UploadFailed(Exception):
    """A request failed without advancing the local byte cursor."""

    def __init__(
        self, message: str, status: int | None = None, *, retryable: bool = False
    ) -> None:
        """Keep error text local so server responses never reach status."""
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class Destination:
    """A single hook's private transport and workflow identity."""

    # Whether a session not yet stored may be posted with no step in it.
    starts_empty: ClassVar[bool] = True
    client: httpx.Client
    url: str
    key: str
    mask: Scrubber
    project: Path
    run: dict[str, str]
    periods: TracingPeriods
    cli: WorkflowCli
    seat: str | None = None
    #: Where the session's hooks find a refusal to show; None shows none.
    notice: str | None = None
    #: Retry attempts stop sending when the shared budget is spent.
    deadline: float | None = None

    def check_periods(self) -> None:
        """Discard stale reads even when the project was reconnected during a send."""
        if state.Settings.read(self.cli).periods(self.project) != self.periods:
            raise UploadFailed("workflow tracing settings changed")

    def post(self, route: str, body: dict[str, Any]) -> httpx.Response:
        """Send while the project and CLI are enabled."""
        # Review #4333: turning tracing off can overtake a request past this check;
        # any steps in its body were written while tracing was on, and holding the
        # switch lock across the request would make `off` wait for the network.
        self.check_periods()
        options: dict[str, Any] = {}
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise UploadFailed("retry budget elapsed")
            options["timeout"] = httpx.Timeout(remaining)
        try:
            response = self.client.post(
                f"{self.url}/{route}",
                headers=state.workflow_headers(self.key),
                json=body,
                **options,
            )
        except httpx.InvalidURL as exc:
            raise UploadFailed(f"network error sending {route}") from exc
        except httpx.HTTPError as exc:
            raise UploadFailed(
                f"network error sending {route}", retryable=True
            ) from exc
        if self.notice:
            # A marker that cannot be written must not stop the send.
            with suppress(OSError):
                _note_reply(self.notice, response.status_code)
        return response


def _note_reply(marker: str, status: int) -> None:
    """Save a refusal not yet told. A 200 clears it, as does a batch's 409 (its
    position), which the API sends only once it has taken the key."""
    pending, shown = Path(f"{marker}.pending"), Path(f"{marker}.shown")
    if status in (200, 409):
        pending.unlink(missing_ok=True)
        shown.unlink(missing_ok=True)
    elif status in NOTICES:
        if shown.is_file() and shown.read_text() == str(status):
            # An older reason that was never shown must not show now.
            pending.unlink(missing_ok=True)
        else:
            state.replace_file(pending, str(status))


def _is_retryable_status(status: int) -> bool:
    """Whether a refused workflow request may succeed on retry."""
    return status in (408, 429) or 500 <= status <= 599


def _refused(route: str, status: int) -> UploadFailed:
    """Report a refused operation without echoing its response body."""
    return UploadFailed(
        f"platform refused {route} ({status})",
        status,
        retryable=_is_retryable_status(status),
    )


def _tokens(steps: list[dict[str, Any]]) -> int:
    """Count the tokens of the steps a split batch leaves for later."""
    return sum(
        metrics["prompt_tokens"] + (metrics["completion_tokens"] or 0)
        for step in steps
        if (metrics := step.get("metrics")) is not None
    )


@dataclass
class Session:
    """The acknowledged counters and file checkpoint of a lead or subagent."""

    path: Path
    file: Path
    root: Path
    row: dict[str, Any]
    #: Files the session filled before `file`; the byte cursor runs through them all.
    earlier: tuple[Path, ...] = ()
    #: When the parent's turns began, which a sub-agent's own log never says.
    parent_turns: list[str | None] | None = None
    #: A verified range for readers whose transcript can be rewritten between hooks.
    read_window: tuple[int, bytes] | None = None
    #: Zero-cursor fields shared by a new session and a rewind to the start.
    INITIAL_CURSOR: ClassVar[dict[str, Any]] = {
        "offset": 0,
        "base_step": 0,
        "base_tokens": 0,
        "interval": None,
        "carried": None,
    }
    folder: Path | None = None
    cutting: bool = False
    read_through: int | None = None

    @property
    def state_dir(self) -> Path:
        """Private per-lead state folder shared across cut runs."""
        return self.folder or self.path.with_suffix("")

    @property
    def started(self) -> bool:
        """Whether this session has attempted a batch, even if the reply was lost."""
        return bool(self.row["last_batch"] or self.row.get("pending"))

    @property
    def unread(self) -> bool:
        """Whether nothing of the log was used, nor a fork's copied turns skipped."""
        row = self.row
        return not (self.started or row["offset"] or "copy_end" in row)

    def skip_copy(self, end: int, carried: dict[str, Any] | None = None) -> None:
        """Start a fork's reading at *end*, after the turns copied from its parent.
        *carried* is what the reader has to know of them."""
        self.row.update(offset=end, copy_end=end, carried=carried, copy_carried=carried)

    def read(self) -> bytes:
        """Read from the last complete piece, retaining pending lines on disk."""
        skip, parts = self.row["offset"], []
        for file in (*self.earlier, self.file):
            with open_confined_bytes(file, root=self.root) as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(min(skip, size))
                parts.append(stream.read())
                skip = max(skip - size, 0)
        data = b"".join(parts)
        if self.read_through is not None:
            return data[: max(0, self.read_through - self.row["offset"])]
        return data

    def save(self, **changes: Any) -> None:
        """Publish counters and their cursor together for status and recovery."""
        self.row.update(changes)
        state.write_state(self.path, self.row)

    def error(self, exc: UploadFailed) -> None:
        """Record a safe diagnostic for se workflow status."""
        self.save(
            last_error=dict(
                at=datetime.now(UTC).isoformat(), status=exc.status, message=str(exc)
            )
        )

    @contextmanager
    def record_refusal(self) -> Iterator[None]:
        """Keep malformed or oversized requests local to this session."""
        try:
            yield
        except UploadFailed as exc:
            self.error(exc)
            if exc.status not in (413, 422):
                raise

    def end(
        self,
        target: Destination,
        *,
        whole_run: bool = False,
        done: bool = False,
        cleanup: bool = True,
    ) -> None:
        """End a session or its implicit run after the final batches. With *done*, the
        end is the one `se workflow done` saved, and says that the run is over."""
        body: dict[str, Any] = target.run.copy()
        if done:
            body.update(state.RUN_ENDED)
        elif not whole_run:
            body.update(cli=self.row["cli"], session=self.row["session"])
        response = target.post("end", body)
        if response.status_code not in (200, 404):
            raise _refused("end", response.status_code)
        if not self.row.get("pending"):
            self.save(last_error=None)
            if cleanup and target.cli.on_ended is not None:
                target.cli.on_ended(self)

    def recover_receipt(self, target: Destination) -> tuple[int, int, bool]:
        """Ask for the authoritative counters without replaying obsolete bytes."""
        row = self.row
        body = dict(
            target.run,
            cli=row["cli"],
            session=row["session"],
            parent_session=row.get("parent_session"),
            seat=row["seat"],
            batch=row["last_batch"] + 1,
            steps=[],
        )
        return self._receipt(target.post("batches", body), body)

    def _discard_pending(self, target: Destination, data: bytes) -> tuple[bytes, bytes]:
        """Recover the server position without resending discarded text."""
        row = self.row
        pending = row["pending"]
        if pending["length"] > len(data):
            raise UploadFailed("transcript shortened during retry")
        batch, step, stored = self.recover_receipt(target)
        # The read can include an unfinished turn beyond the discarded piece.
        consumed = pending["consumed"]
        if not stored and batch > row["last_batch"]:
            row["base_tokens"] = pending.get("total_tokens", row["base_tokens"])
        row.update(last_batch=batch, last_step_id=step, offset=row["offset"] + consumed)
        row["carried"] = pending.get("carried")
        return data[:consumed], data[consumed:]

    def reset_position(
        self,
        target: Destination,
        *,
        rewind: bool = False,
        reset: float | None = None,
    ) -> None:
        """Align saved reader state with a rewind or a repaired switch history."""
        start = self.row.get("copy_end", 0)
        changes: dict[str, Any] = (
            {
                **self.INITIAL_CURSOR,
                "offset": max(self.row.get("start_offset", 0), start),
                "carried": self.row.get("copy_carried"),
            }
            if rewind
            else dict(
                reset=reset,
                # With nothing read yet, a reader takes no interval as the log's start.
                interval=1 if self.row["offset"] > start else None,
                pending=None,
                base_step=self.row["last_step_id"],
            )
        )
        saved = self.row.get("saved")
        if target.cli.reset_saved is not None and isinstance(saved, dict):
            changes["saved"] = target.cli.reset_saved(saved, rewind)
        elif not rewind:
            changes["saved"] = {}
        self.save(**changes)

    def reset_history(self, target: Destination, data: bytes) -> bytes:
        """Discard old checkpoints before transferring newly captured wakes."""
        row = self.row
        reset = state.reset_time(target.periods)
        if reset is not None and row.get("reset") != reset:
            discarded = b""
            if row.get("pending"):
                discarded, data = self._discard_pending(target, data)
            self.reset_position(target, rewind=False, reset=reset)
            if discarded and target.cli.on_confirmed is not None:
                target.cli.on_confirmed(self, discarded)
        return data

    def send(
        self,
        target: Destination,
        data: bytes,
        *,
        final_at: int | None,
        force: bool,
        batches: list[list[str]],
    ) -> None:
        """Replay an outstanding request before processing bytes appended since it."""
        row = self.row
        data = self.reset_history(target, data)
        while True:
            pending = row.get("pending")
            if self.parent_turns is not None and not pending:
                known = row.get("carried") or {}
                row["carried"] = {**known, "parent": self.parent_turns}
            length = pending["length"] if pending else len(data)
            if length > len(data):
                raise UploadFailed("transcript shortened during retry")
            target.check_periods()
            if pending and target.cli.project_stateful is not None:
                # The current switches reveal whether later private work is still
                # active; the pending receipt can wait until an idle wake.
                probe = target.cli.project_stateful(
                    self, data, {"periods": target.periods}
                )
                if getattr(probe, "held", False):
                    return
            periods = target.periods
            if pending:
                periods = TracingPeriods(
                    periods.boundaries[: pending.get("switches", 0)]
                )
            final = final_at is not None
            limit = final_at - row["offset"] if final_at is not None else None
            named = pending.get("batches") if pending else batches
            # Only a CLI whose hooks name finished replies has a reader that takes them.
            extra: dict[str, Any] = {"batches": named} if named else {}
            options: dict[str, Any] = dict(
                next_step_id=row["base_step"] + 1,
                subagent=bool(row.get("parent_session")),
                final=pending["final"] if pending else final,
                final_before=pending.get("final_before") if pending else limit,
                force=pending["force"] if pending else force,
                periods=periods,
                previous=row.get("interval"),
                carried=row.get("carried"),
                **extra,
            )
            if target.cli.project_stateful is not None:
                piece = target.cli.project_stateful(self, data[:length], options)
            else:
                piece = target.cli.project_session(data[:length], **options)
            skip = row["last_step_id"] - row["base_step"]
            steps = piece.steps[skip:]
            # Usage with no step of its own still has to reach the server.
            unsent = (
                row["last_batch"]
                and skip == len(piece.steps)
                and (piece.total_tokens or 0) > _tokens(piece.steps)
            )
            if (
                not steps
                and not unsent
                and (
                    (row["last_batch"] and not row.get("reopen"))
                    or (
                        not self.started
                        and (target.periods.boundaries or not target.starts_empty)
                    )
                )
                and not pending
            ):
                if skip == len(piece.steps) and (
                    piece.consumed or target.cli.project_stateful
                ):
                    self._advance(piece)
                    if piece.consumed and target.cli.on_confirmed is not None:
                        target.cli.on_confirmed(self, data[: piece.consumed])
                return

            # Save the byte boundary and flags without copying transcript text.
            request = pending or dict(
                length=length,
                switches=len(periods.boundaries),
                final=final,
                final_before=limit,
                force=force,
                reopen=row.get("reopen", False),
                count=len(steps),
                batches=batches,
            )
            count = request["count"]
            metadata = {
                name: target.mask(value)
                for name in ("model_name", "agent_version")
                if (value := getattr(piece, name))
            }
            body = dict(
                target.run,
                cli=row["cli"],
                session=row["session"],
                seat=row["seat"],
                parent_session=row.get("parent_session"),
                batch=row["last_batch"] + 1,
                reopen=request["reopen"],
                steps=scrub_structure(steps[:count], target.mask),
            )
            if skip <= len(piece.steps):
                body.update(metadata)
                tokens = piece.total_tokens
                if tokens is not None and skip + count < len(piece.steps):
                    tokens -= _tokens(piece.steps[skip + count :])
                if tokens is not None or row["base_tokens"]:
                    body["total_tokens"] = row["base_tokens"] + (tokens or 0)
                    request["total_tokens"] = body["total_tokens"]
            request.update(consumed=piece.consumed, carried=piece.carried)
            self.save(pending=request)
            response = target.post("batches", body)
            status = response.status_code
            if status == 413 and count > 1:
                self.save(pending={**request, "count": count // 2})
                continue
            batch, step, stored = self._receipt(response, body)
            if stored and request["reopen"]:
                row["reopen"] = False
            row.update(last_batch=batch, last_step_id=step, pending=None)
            if step < row["base_step"]:
                self.reset_position(target, rewind=True)
                data = self.read()
                continue
            if step == piece.next_step_id - 1:
                consumed_slice = data[: piece.consumed]
                self._advance(piece)
                if target.cli.on_confirmed is not None:
                    target.cli.on_confirmed(self, consumed_slice)
                data = data[piece.consumed :]
                if not pending and not row.get("reopen") and batch:
                    return
            else:
                self.save()
                if (
                    step > piece.next_step_id - 1
                    and not pending
                    and not row.get("reopen")
                ):
                    return

    def _receipt(
        self, response: httpx.Response, body: dict[str, Any]
    ) -> tuple[int, int, bool]:
        """Read the authoritative position (gap or lost reply) and note a 200."""
        status = response.status_code
        row = self.row
        if status == 413 and len(body["steps"]) == 1:
            step_body = body["steps"][0]
            size = len(
                json.dumps(
                    step_body, ensure_ascii=False, separators=(",", ":")
                ).encode()
            )
            raise UploadFailed(
                f"platform refused step {step_body['step_id']} ({size} bytes, 413)",
                status,
            )
        if status not in (200, 409):
            raise _refused("batch", status)
        try:
            receipt = response.json()
            if status == 409:
                receipt = receipt["detail"]
            batch, step = receipt["last_batch"], receipt["last_step_id"]
            if (
                type(batch) is not int
                or type(step) is not int
                or min(batch, step) < 0
                or (batch, step) == (row["last_batch"], row["last_step_id"])
            ):
                raise ValueError
            stored = status == 200 and receipt["stored"] is True
        except (KeyError, TypeError, ValueError) as exc:
            raise UploadFailed("invalid batch receipt") from exc

        if status == 200:
            row.update(last_sent_at=datetime.now(UTC).isoformat(), last_error=None)
            row["run_id"] = receipt.get("run_id")
        return batch, step, stored

    def _advance(self, piece: SessionPiece) -> None:
        """Advance the byte cursor only when every step in its piece was accepted."""
        saved = getattr(piece, "saved", None)
        extra = {"saved": saved} if saved is not None else {}
        self.save(
            offset=self.row["offset"] + piece.consumed,
            interval=piece.interval,
            carried=piece.carried,
            base_step=self.row["last_step_id"],
            base_tokens=self.row["base_tokens"] + (piece.total_tokens or 0),
            **extra,
        )
