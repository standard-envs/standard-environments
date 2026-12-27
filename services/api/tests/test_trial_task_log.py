"""STA-1624: the log a trial's version names is one of the trial's artifacts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import PurePath, PurePosixPath
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response

from ge_api.routers import trials
from ge_api.services import trial_artifacts as ta
from ge_api.services.regrade import RegradeRoot
from ge_core.layer_manifest import LayerEntry, digest_bytes
from ge_core.ports.identity import Principal, Role

LOG = "live/combined.log"
SECRET = "ghp_" + "1234567890abcdef" * 2 + "1234"
TEXT = f"10:00:01  planner  says  Start.\n10:00:02  builder  runs  echo {SECRET}\n"
TOML = '[metadata.ge]\nlive_log = "live/combined.log"\n'


class _Store:
    """Stored objects by digest, read as the artifact readers ask for them."""

    def __init__(self, blobs: dict[str, bytes]) -> None:
        """Hold *blobs*."""
        self.blobs = blobs

    def open_reader(self, digest: str, **_options: Any) -> Any:
        """A stream of one object."""
        import io

        return io.BytesIO(self.blobs[digest])

    def read_range(self, digest: str, start: int, end: int) -> bytes:
        """The inclusive byte range of one object."""
        return self.blobs[digest][start : end + 1]


def _trial(
    files: dict[str, str], tmp_path: Any = None, **fields: Any
) -> ta.ResolvedTrialArtifacts:
    """A team trial holding *files*, stored, or on this host with *tmp_path*."""
    held = {f"j/t/{path}": text.encode() for path, text in files.items()}
    if tmp_path is not None:
        for path, body in held.items():
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_bytes(body)
        root: PurePath = tmp_path / "j"
        tree = None
    else:
        root = PurePosixPath("j")
        blobs = {digest_bytes(body): body for body in held.values()}
        entries = {
            path: LayerEntry(path=path, digest=digest_bytes(body), size=len(body))
            for path, body in held.items()
        }
        tree = ta.StoredTree(storage=cast(Any, _Store(blobs)), entries=entries)
    return ta.ResolvedTrialArtifacts(
        uuid4(), root / "t", root, "team-harness", tree=tree, **fields
    )


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "local"])
def test_the_named_log_is_listed_and_read_whole_and_masked(tmp_path, stored):
    """One row beside the traces, and both of its reads mask a credential."""
    files = {LOG: TEXT, "agent/lead/trajectory.json": "{}"}
    trial = _trial(files, None if stored else tmp_path, task_log=LOG)

    rows, _ = ta.artifact_page(trial, "", outputs=False)
    log = next(row for row in rows if row.name == LOG)
    assert (log.kind, log.media_type) == ("task-log", "text/plain")
    assert log.size_bytes == len(TEXT)

    preview = ta.read_artifact(trial, LOG)
    download = ta.open_artifact_download(trial, LOG)
    assert preview is not None and download is not None
    whole = "".join(cast(Any, download.chunks))
    for text in (preview.text, whole):
        assert text.startswith("10:00:01  planner  says  Start.\n10:00:02  builder")
        assert SECRET not in text


@pytest.mark.parametrize(
    ("files", "task_log"),
    [({"agent/lead/trajectory.json": "{}"}, LOG), ({LOG: TEXT}, None)],
    ids=["no-file", "no-name"],
)
def test_a_missing_file_or_an_unnamed_one_is_no_artifact(files, task_log):
    """A log-like file that the version does not name is never served to a reader."""
    trial = _trial(files, task_log=task_log)
    rows, _ = ta.artifact_page(trial, "", outputs=False)
    assert LOG not in [row.name for row in rows]
    assert ta.read_artifact(trial, LOG) is None
    assert ta.open_artifact_download(trial, LOG) is None


def test_a_task_that_names_its_agents_own_output_lists_that_file_once():
    """The log's row takes the place of the raw agent output's."""
    trial = replace(
        _trial({"agent/codex.txt": TEXT, "agent/trajectory.json": "{}"}),
        agent_name="codex",
    )
    kinds = {
        named: [
            row.kind
            for row in ta.artifact_page(replace(trial, task_log=named), "")[0]
            if row.name == "agent/codex.txt"
        ]
        for named in (None, "agent/codex.txt")
    }
    assert kinds == {None: ["agent-transcript"], "agent/codex.txt": ["task-log"]}


def test_a_log_named_as_a_trajectory_leaves_the_trajectory_as_it_was():
    """Any other catalog row keeps its kind, which its readers rely on."""
    trial = _trial({"agent/trajectory.json": "{}"}, task_log="agent/trajectory.json")
    rows, _ = ta.artifact_page(trial, "", outputs=False)
    assert [row.kind for row in rows] == ["agent-trajectory"]


async def _named(
    monkeypatch: pytest.MonkeyPatch,
    *,
    copy: str | None = None,
    bundle: Any = None,
    task_id: Any = "task",
    imported_history: Any = None,
    job: Any = None,
    job_id: Any = ...,
) -> tuple[str | None, AsyncMock, AsyncMock]:
    """The log a trial's version names: from its stored *copy*, else its *bundle*."""
    display = AsyncMock(return_value=None if copy is None else ("", copy, None))
    read = AsyncMock(
        side_effect=bundle if isinstance(bundle, Exception) else None,
        return_value=bundle,
    )
    monkeypatch.setattr("ge_api.services.task_display.stored_task_display", display)
    monkeypatch.setattr("ge_api.services.regrade.read_bundle_files", read)
    session = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(archive_digest="sha256:a")),
        scalar=AsyncMock(return_value=imported_history),
        close=AsyncMock(),
    )
    storage = SimpleNamespace(is_transient=lambda _error: True)
    trial = SimpleNamespace(
        trial_id=uuid4(),
        task_id=task_id,
        job_id=uuid4() if job_id is ... else job_id,
    )
    kwargs: dict[str, Any] = {} if job is None else {"job": job}
    name = await ta.trial_task_log(
        cast(Any, session), cast(Any, trial), cast(Any, storage), **kwargs
    )
    return name, session.get, read


async def test_the_name_comes_from_the_stored_copy_of_the_versions_task_toml(
    monkeypatch,
):
    """The copy answers without a read of the bundle."""
    name, _, read = await _named(monkeypatch, copy=TOML)
    assert name == LOG
    read.assert_not_awaited()


@pytest.mark.parametrize(
    ("toml", "expected"),
    [
        (TOML, LOG),
        ("", None),
        ('[metadata.ge]\nlive_log = "verifier/reward-details.json"\n', None),
        ("not toml", None),
    ],
    ids=["named", "unset", "grader-folder", "unreadable"],
)
async def test_a_version_with_no_stored_copy_is_read_from_its_bundle(
    monkeypatch, toml, expected
):
    """Only a name the live view takes counts, so no grader file can be named."""
    files = {"task.toml": toml.encode()}
    name, _, _ = await _named(monkeypatch, bundle=files)
    assert name == expected


async def test_deeply_nested_task_toml_recursion_error_returns_none(monkeypatch):
    """A task.toml deep enough to hit RecursionError names no log instead of 500."""
    deeply_nested = "a = " + "[" * 2000 + "]" * 2000
    name, _, _ = await _named(monkeypatch, copy=deeply_nested)
    assert name is None


async def test_a_bundle_that_cannot_be_read_leaves_the_other_traces_listed(
    monkeypatch, caplog
):
    """A storage failure names no log, and says so in the API's own log."""
    name, _, _ = await _named(monkeypatch, bundle=OSError("storage is down"))
    assert name is None
    assert "live log" in caplog.text


async def test_a_trial_of_no_stored_task_asks_for_none(monkeypatch):
    """A trial with no stored task id has no name to read."""
    name, get, _ = await _named(monkeypatch, copy=TOML, task_id=None)
    assert name is None
    get.assert_not_awaited()


async def test_unmatched_import_reads_no_filing_target_task_log(monkeypatch):
    """ADR-0076 unmatched imports (`imported_history.version is None`) name no log."""
    name, get, _ = await _named(
        monkeypatch, copy=TOML, imported_history={"version": None}
    )
    assert name is None
    get.assert_not_awaited()


async def test_matched_import_reads_its_versions_task_log(monkeypatch):
    """An imported trial matching a stored version still reads that version's log."""
    name, get, _ = await _named(monkeypatch, copy=TOML, imported_history={"version": 1})
    assert name == LOG
    get.assert_awaited_once()


async def test_trial_task_log_reuses_job_only_when_job_id_matches(monkeypatch):
    """A preloaded job supplies imported_history only when its job_id matches trial."""
    display = AsyncMock(return_value=("", TOML, None))
    monkeypatch.setattr("ge_api.services.task_display.stored_task_display", display)
    storage = cast(Any, SimpleNamespace(is_transient=lambda _error: True))

    matched_job_id = uuid4()
    trial_same = SimpleNamespace(
        trial_id=uuid4(), task_id="task-b", job_id=matched_job_id
    )
    session_same = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(archive_digest="sha256:a")),
        scalar=AsyncMock(return_value={"version": 1}),
        close=AsyncMock(),
    )
    preloaded_unknown = SimpleNamespace(
        job_id=matched_job_id, imported_history={"version": None}
    )
    assert (
        await ta.trial_task_log(
            cast(Any, session_same),
            cast(Any, trial_same),
            storage,
            job=cast(Any, preloaded_unknown),
        )
        is None
    )
    session_same.scalar.assert_not_awaited()
    session_same.get.assert_not_awaited()

    other_job_id = uuid4()
    trial_other = SimpleNamespace(
        trial_id=uuid4(), task_id="task-b", job_id=other_job_id
    )
    session_other = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(archive_digest="sha256:a")),
        scalar=AsyncMock(return_value={"version": None}),
        close=AsyncMock(),
    )
    wrong_job = SimpleNamespace(job_id=uuid4(), imported_history={"version": 2})
    assert (
        await ta.trial_task_log(
            cast(Any, session_other),
            cast(Any, trial_other),
            storage,
            job=cast(Any, wrong_job),
        )
        is None
    )
    session_other.scalar.assert_awaited_once()
    session_other.get.assert_not_awaited()


@pytest.mark.parametrize("with_secrets", [False, True], ids=["no-secrets", "secrets"])
@pytest.mark.parametrize("regrade", [False, True], ids=["original", "regrade"])
@pytest.mark.parametrize(
    ("version", "expected"), [(None, False), (1, True)], ids=["unknown", "matched"]
)
async def test_resolve_respects_imported_version_on_original_and_regrade(
    monkeypatch, with_secrets, regrade, version, expected
):
    """Unmatched imports and their regrades never serve filing-target task logs."""
    display = AsyncMock(return_value=("", TOML, None))
    monkeypatch.setattr("ge_api.services.task_display.stored_task_display", display)
    orig = _row(task_id=uuid4())
    shown = _row(task_id=uuid4()) if regrade else orig
    orig_tree = _trial({LOG: TEXT, "agent/lead/trajectory.json": "{}"})
    regrade_tree = _trial({LOG: "regrade-own", "agent/lead/trajectory.json": "{}"})
    if regrade:
        monkeypatch.setattr(
            "ge_api.services.regrade.resolve_regrade_roots",
            AsyncMock(
                return_value={
                    shown.trial_id: RegradeRoot(trial=orig, source_agent_job_id=None)
                }
            ),
        )
    task_row = SimpleNamespace(archive_digest="sha256:a")
    history = {"version": version}
    if not with_secrets:
        answers: list[Any] = [shown, shown]
        if regrade:
            answers.extend([orig, history])
        else:
            answers.extend([history])
        session = _Session(
            *answers,
            job_row=(orig.trial_id if regrade else None, None, None, None),
        )
        session.get = AsyncMock(return_value=task_row)

        async def locate(
            _session: Any, row: Any, *, phase: str | None = None, **_options: Any
        ) -> Any:
            """Return stored trees for original and regrade without agent phase."""
            if phase is not None:
                return None
            return orig_tree if row.trial_id == orig.trial_id else regrade_tree

        monkeypatch.setattr(ta, "locate_trial_artifacts", locate)
        resolved = await ta.resolve_trial_artifacts(
            cast(Any, session),
            READER,
            shown.trial_id,
            secrets=None,
            task_storage=cast(Any, object()),
        )
    else:
        job = SimpleNamespace(
            job_id=shown.job_id,
            output_dir="/jobs/j",
            purged_at=None,
            retry_of_trial_id=orig.trial_id if regrade else None,
            source_agent_job_id=None,
            source_agent_provenance=None,
            external_ref=None,
            imported_history=history,
        )
        answers = [shown, shown]
        if regrade:
            answers.extend([orig, history])
        session = _Session(*answers)

        async def get_row(model: Any, pk: Any, **_options: Any) -> Any:
            """Return job for JobSubmission and task_row for Task."""
            return job if pk == shown.job_id else task_row

        session.get = AsyncMock(side_effect=get_row)
        monkeypatch.setattr(
            ta,
            "_locate_job_trial",
            AsyncMock(side_effect=[regrade_tree if regrade else orig_tree, None]),
        )
        monkeypatch.setattr(
            ta,
            "locate_trial_artifacts",
            AsyncMock(side_effect=[None, orig_tree]),
        )
        scrub_fn = lambda text: text.replace(SECRET, "[masked]")  # noqa: E731
        monkeypatch.setattr(
            ta, "build_run_scrubber_for_job", AsyncMock(return_value=scrub_fn)
        )
        resolved = await ta.resolve_trial_artifacts(
            cast(Any, session),
            READER,
            shown.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
    assert resolved is not None
    rows = ta.artifact_page(resolved, "", False)[0]
    assert (resolved.task_log == LOG) is expected
    assert (LOG in [row.name for row in rows]) is expected
    preview = ta.read_artifact(resolved, LOG)
    download = ta.open_artifact_download(resolved, LOG)
    if expected:
        assert preview is not None and "planner  says  Start." in preview.text
        assert SECRET not in preview.text
        assert download is not None
        body = "".join(cast(Any, download.chunks))
        assert "planner  says  Start." in body and SECRET not in body
    else:
        assert preview is None
        assert download is None
        assert [row.name for row in rows] == ["agent/lead/trajectory.json"]
    await resolved.aclose()


class _Session:
    """A session that answers each `scalar` in turn and one optional job lookup."""

    def __init__(
        self,
        *answers: Any,
        job_row: tuple[Any, Any, Any, Any] | None = (None, None, None, None),
    ) -> None:
        """Queue *answers* for `scalar` and *job_row* for `execute`."""
        self.scalar = AsyncMock(side_effect=answers)
        self.execute = AsyncMock(
            return_value=SimpleNamespace(one_or_none=lambda: job_row)
        )
        self.get: AsyncMock = AsyncMock(return_value=None)
        self.close = AsyncMock()


def _row(**fields: Any) -> Any:
    """A stored trial row."""
    return SimpleNamespace(trial_id=uuid4(), job_id=uuid4(), **fields)


READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)


async def _resolved(
    monkeypatch: pytest.MonkeyPatch,
    session: _Session,
    trial: Any,
    trees: dict,
    agent_trees: dict | None = None,
    **asks: Any,
) -> tuple[ta.ResolvedTrialArtifacts, AsyncMock]:
    """Resolve *trial*, each trial's files found in *trees* by its id, and those of a
    run graded on a machine of its own in *agent_trees* too."""

    async def locate(
        _session: Any, row: Any, *, phase: str | None = None, **_options: Any
    ) -> Any:
        """The stored tree of one trial, or its agent phase's, None when it has none."""
        if phase is not None:
            assert phase == "agent"
            return (agent_trees or {}).get(row.trial_id)
        return trees[row.trial_id]

    monkeypatch.setattr(ta, "locate_trial_artifacts", locate)
    named = AsyncMock(return_value=LOG)
    monkeypatch.setattr(ta, "trial_task_log", named)
    resolved = await ta.resolve_trial_artifacts(
        cast(Any, session), READER, trial.trial_id, secrets=None, **asks
    )
    assert resolved is not None
    return resolved, named


async def test_public_task_stranger_cannot_read_stored_task_log(monkeypatch):
    """Public-task trace or campaign-board visibility does not grant task_log."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services import visibility

    trial = _row()
    seen_queries: list[str] = []
    log_acl_calls = 0
    job_acl_calls: list[bool] = []
    trace_acl_calls = 0

    orig_job_logs_readable = visibility.job_logs_readable_to
    orig_job_readable = visibility.job_readable_to
    orig_trace_visible = ta.trial_traces_visible_to

    def spy_job_logs_readable(principal: Any, job_ids: Any) -> Any:
        """Record calls to `job_logs_readable_to`."""
        nonlocal log_acl_calls
        log_acl_calls += 1
        return orig_job_logs_readable(principal, job_ids)

    def spy_job_readable(principal: Any, job_ids: Any, *, board: bool) -> Any:
        """Record the `board` flag passed to `job_readable_to`."""
        job_acl_calls.append(board)
        return orig_job_readable(principal, job_ids, board=board)

    def spy_trace_visible(principal: Any) -> Any:
        """Count calls to `trial_traces_visible_to`."""
        nonlocal trace_acl_calls
        trace_acl_calls += 1
        return orig_trace_visible(principal)

    monkeypatch.setattr(visibility, "job_logs_readable_to", spy_job_logs_readable)
    monkeypatch.setattr(visibility, "job_readable_to", spy_job_readable)
    monkeypatch.setattr(ta, "trial_traces_visible_to", spy_trace_visible)

    class _RecordingSession:
        """Session stub that records compiled PostgreSQL statements for `scalar`."""

        def __init__(self, *answers: Any) -> None:
            """Queue *answers* for successive `scalar` calls."""
            self._answers = list(answers)
            self.close = AsyncMock()

        async def scalar(self, stmt: Any) -> Any:
            """Record compiled *stmt* and return the next queued answer."""
            seen_queries.append(str(stmt.compile(dialect=postgresql.dialect())))
            return self._answers.pop(0)

    session = _RecordingSession(trial, None)
    resolved, named = await _resolved(
        monkeypatch,
        cast(Any, session),
        trial,
        {trial.trial_id: _trial({"agent/lead/trajectory.json": "{}", LOG: TEXT})},
        task_storage=cast(Any, object()),
    )
    assert resolved.task_log is None
    assert [row.name for row in ta.artifact_page(resolved, "", False)[0]] == [
        "agent/lead/trajectory.json"
    ]
    assert ta.read_artifact(resolved, LOG) is None
    assert ta.open_artifact_download(resolved, LOG) is None
    named.assert_not_awaited()
    assert trace_acl_calls == 1
    assert log_acl_calls == 1
    assert job_acl_calls == [False]
    assert len(seen_queries) == 2
    acl_sql = seen_queries[1]
    assert "JOIN job_submissions" in acl_sql
    assert "trials.owner_only" in acl_sql
    assert "owner_only" in acl_sql
    assert "custom_benchmark_shares" in acl_sql
    assert "organization_members" in acl_sql
    assert "campaign_tasks" not in acl_sql
    assert "campaigns" not in acl_sql


async def test_regrade_both_legs_enforce_non_board_run_log_acl_and_trial_evidence(
    monkeypatch,
):
    """Both regrade legs enforce `job_logs_readable_to` plus trial privacy with
    zero campaign-board grants, admitting permitted runs and denying others."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services import visibility

    graded, regrade = _row(), _row()
    seen_queries: list[str] = []
    log_acl_calls = 0
    orig_job_logs_readable = visibility.job_logs_readable_to

    def spy_job_logs_readable(principal: Any, job_ids: Any) -> Any:
        """Count `job_logs_readable_to` calls across both regrade legs."""
        nonlocal log_acl_calls
        log_acl_calls += 1
        return orig_job_logs_readable(principal, job_ids)

    monkeypatch.setattr(visibility, "job_logs_readable_to", spy_job_logs_readable)
    monkeypatch.setattr(
        "ge_api.services.regrade.resolve_regrade_roots",
        AsyncMock(
            return_value={
                regrade.trial_id: RegradeRoot(trial=graded, source_agent_job_id=None)
            }
        ),
    )

    class _RecordingSession:
        """Session stub recording compiled PostgreSQL statements for `scalar`."""

        def __init__(
            self,
            *answers: Any,
            job_row: tuple[Any, Any, Any, Any] | None = (None, None, None, None),
        ) -> None:
            """Queue *answers* for successive `scalar` calls."""
            self._answers = list(answers)
            self._job_row = job_row
            self.close = AsyncMock()

        async def scalar(self, stmt: Any) -> Any:
            """Record compiled *stmt* and return the next queued answer."""
            seen_queries.append(str(stmt.compile(dialect=postgresql.dialect())))
            return self._answers.pop(0)

        async def execute(self, stmt: Any) -> Any:
            """Record compiled *stmt* and return the queued job lookup tuple."""
            seen_queries.append(str(stmt.compile(dialect=postgresql.dialect())))
            return SimpleNamespace(one_or_none=lambda: self._job_row)

    # Permitted control: both legs authorized -> list, preview, and download succeed.
    permitted_session = _RecordingSession(
        regrade, regrade, graded, job_row=(graded.trial_id, None, None, None)
    )
    resolved_ok, _ = await _resolved(
        monkeypatch,
        cast(Any, permitted_session),
        regrade,
        {
            graded.trial_id: _trial({LOG: TEXT}),
            regrade.trial_id: _trial({"agent/lead/trajectory.json": "{}"}),
        },
        task_storage=cast(Any, object()),
    )
    assert resolved_ok.task_log == LOG
    assert LOG in [row.name for row in ta.artifact_page(resolved_ok, "", False)[0]]
    assert ta.read_artifact(resolved_ok, LOG) is not None
    assert ta.open_artifact_download(resolved_ok, LOG) is not None
    assert log_acl_calls == 2
    # Queries 1 (regrade) and 3 (graded root) are both `_readable_log_trial` checks.
    for acl_sql in (seen_queries[1], seen_queries[3]):
        assert "JOIN job_submissions" in acl_sql
        assert "trials.job_id =" in acl_sql
        assert "trials.owner_only" in acl_sql
        assert "campaign_tasks" not in acl_sql
        assert "campaigns" not in acl_sql

    # Denial control: regrade readable, graded root denied (campaign-only/private).
    denied_session = _RecordingSession(
        regrade, regrade, None, job_row=(graded.trial_id, None, None, None)
    )
    resolved_denied, named_denied = await _resolved(
        monkeypatch,
        cast(Any, denied_session),
        regrade,
        {
            graded.trial_id: _trial({LOG: TEXT}),
            regrade.trial_id: _trial({"agent/lead/trajectory.json": "{}", LOG: "nope"}),
        },
        task_storage=cast(Any, object()),
    )
    assert resolved_denied.task_log is None
    assert LOG not in [
        row.name for row in ta.artifact_page(resolved_denied, "", False)[0]
    ]
    assert ta.read_artifact(resolved_denied, LOG) is None
    assert ta.open_artifact_download(resolved_denied, LOG) is None
    named_denied.assert_not_awaited()


async def test_custom_launcher_team_lists_seat_traces_and_task_log():
    """STA-1673 persisted team seats and STA-1624 task_log resolve together."""
    trial = replace(
        _trial({LOG: TEXT, "agent/planner/trajectory.json": "{}"}),
        agent_name="custom-team",
        team_members_enabled=True,
        task_log=LOG,
    )
    rows, _ = ta.artifact_page(trial, "", outputs=False)
    assert {(row.name, row.kind) for row in rows} == {
        ("agent/planner/trajectory.json", "agent-trajectory"),
        (LOG, "task-log"),
    }


async def test_a_reader_that_does_not_ask_costs_no_read_and_sees_no_log(monkeypatch):
    """Every other caller of the resolve keeps the catalog it had."""
    trial = _row()
    session = _Session(trial)
    resolved, named = await _resolved(
        monkeypatch, session, trial, {trial.trial_id: _trial({LOG: TEXT})}
    )
    assert resolved.task_log is None
    assert LOG not in [row.name for row in ta.artifact_page(resolved, "")[0]]
    named.assert_not_awaited()
    assert session.scalar.await_count == 1


async def test_a_run_that_is_no_regrade_reads_its_own_log(monkeypatch):
    """Its version names the log, and no lineage is walked."""
    trial = _row()
    walk = AsyncMock()
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    resolved, named = await _resolved(
        monkeypatch,
        _Session(trial, trial),
        trial,
        {trial.trial_id: _trial({LOG: TEXT})},
        task_storage=cast(Any, object()),
    )
    assert [row.name for row in ta.artifact_page(resolved, "", False)[0]] == [LOG]
    assert named.await_args is not None and named.await_args.args[1] is trial
    walk.assert_not_awaited()


@pytest.mark.parametrize(
    ("regrade_readable", "source_readable"),
    [(True, True), (True, False), (False, True)],
    ids=["both-readable", "source-not-readable", "regrade-not-readable"],
)
async def test_a_regrade_shows_the_log_of_the_run_it_graded(
    monkeypatch, regrade_readable, source_readable
):
    """Regrade task_log requires run permission on both the regrade and its source run,
    never falls back to the regrade's own tree, and releases every opened bucket."""
    graded, regrade = _row(), _row()
    walk = AsyncMock(
        return_value={
            regrade.trial_id: RegradeRoot(trial=graded, source_agent_job_id=None)
        }
    )
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    held = {
        row.trial_id: SimpleNamespace(close=AsyncMock()) for row in (graded, regrade)
    }
    answers: list[Any] = [regrade, regrade if regrade_readable else None]
    if regrade_readable:
        answers.append(graded if source_readable else None)
    allowed = regrade_readable and source_readable
    resolved, named = await _resolved(
        monkeypatch,
        _Session(*answers, job_row=(graded.trial_id, None, None, None)),
        regrade,
        {
            graded.trial_id: _trial(
                {LOG: TEXT}, reference=cast(Any, held[graded.trial_id])
            ),
            regrade.trial_id: _trial(
                {"agent/lead/trajectory.json": "{}", LOG: "leaked"},
                reference=cast(Any, held[regrade.trial_id]),
            ),
        },
        task_storage=cast(Any, object()),
    )
    names = [row.name for row in ta.artifact_page(resolved, "", False)[0]]
    assert (LOG in names) is allowed
    assert (ta.read_artifact(resolved, LOG) is not None) is allowed
    if allowed:
        assert named.await_args is not None and named.await_args.args[1] is graded
    else:
        named.assert_not_awaited()
    assert walk.await_count == int(regrade_readable)
    await resolved.aclose()
    held[regrade.trial_id].close.assert_awaited_once()
    assert held[graded.trial_id].close.await_count == int(allowed)


@pytest.mark.parametrize("with_secrets", [False, True], ids=["no-secrets", "secrets"])
async def test_regrade_with_missing_source_trees_never_serves_regrade_tree_log(
    monkeypatch, with_secrets
):
    """When both source trees of a regrade are absent, a same-name file on the
    regrade's own tree is never listed, previewed, or downloaded as `task-log`."""
    graded, regrade = _row(), _row()
    walk = AsyncMock(
        return_value={
            regrade.trial_id: RegradeRoot(trial=graded, source_agent_job_id=None)
        }
    )
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    own = _trial({LOG: "wrong source", "agent/lead/trajectory.json": "{}"})
    if not with_secrets:
        resolved, _ = await _resolved(
            monkeypatch,
            _Session(
                regrade, regrade, graded, job_row=(graded.trial_id, None, None, None)
            ),
            regrade,
            {graded.trial_id: None, regrade.trial_id: own},
            task_storage=cast(Any, object()),
        )
    else:
        job = SimpleNamespace(
            job_id=regrade.job_id,
            output_dir="/jobs/j",
            purged_at=None,
            retry_of_trial_id=graded.trial_id,
            source_agent_job_id=None,
            source_agent_provenance=None,
            external_ref=None,
            imported_history=None,
        )
        session = _Session(regrade, regrade, graded)
        session.get = AsyncMock(return_value=job)
        monkeypatch.setattr(ta, "_locate_job_trial", AsyncMock(return_value=own))
        monkeypatch.setattr(ta, "locate_trial_artifacts", AsyncMock(return_value=None))
        monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))
        monkeypatch.setattr(
            ta, "build_run_scrubber_for_job", AsyncMock(return_value=str)
        )
        found = await ta.resolve_trial_artifacts(
            cast(Any, session),
            READER,
            regrade.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
        assert found is not None
        resolved = found
    assert resolved.task_log is None
    assert [row.name for row in ta.artifact_page(resolved, "", False)[0]] == [
        "agent/lead/trajectory.json"
    ]
    assert ta.read_artifact(resolved, LOG) is None
    assert ta.open_artifact_download(resolved, LOG) is None
    await resolved.aclose()


@pytest.mark.parametrize("with_secrets", [False, True], ids=["no-secrets", "secrets"])
async def test_direct_run_without_agent_phase_tree_keeps_own_tree_log(
    monkeypatch, with_secrets
):
    """A non-regrade run with no separate agent phase tree still serves its own log."""
    trial = _row()
    own = _trial({LOG: TEXT, "agent/lead/trajectory.json": "{}"})
    if not with_secrets:
        resolved, _ = await _resolved(
            monkeypatch,
            _Session(trial, trial),
            trial,
            {trial.trial_id: own},
            agent_trees={trial.trial_id: None},
            task_storage=cast(Any, object()),
        )
    else:
        job = SimpleNamespace(
            job_id=trial.job_id,
            output_dir="/jobs/j",
            purged_at=None,
            retry_of_trial_id=None,
            source_agent_job_id=None,
            source_agent_provenance=None,
            external_ref=None,
            imported_history=None,
        )
        session = _Session(trial, trial)
        session.get = AsyncMock(return_value=job)
        monkeypatch.setattr(ta, "_locate_job_trial", AsyncMock(side_effect=[own, None]))
        monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))
        monkeypatch.setattr(
            ta, "build_run_scrubber_for_job", AsyncMock(return_value=str)
        )
        found = await ta.resolve_trial_artifacts(
            cast(Any, session),
            READER,
            trial.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
        assert found is not None
        resolved = found
    assert resolved.task_log == LOG
    assert resolved.log_run is None
    assert (LOG, "task-log") in [
        (row.name, row.kind) for row in ta.artifact_page(resolved, "", False)[0]
    ]
    preview = ta.read_artifact(resolved, LOG)
    download = ta.open_artifact_download(resolved, LOG)
    assert preview is not None and "planner  says  Start." in preview.text
    assert download is not None and "planner  says  Start." in "".join(
        cast(Any, download.chunks)
    )
    await resolved.aclose()


async def test_resolve_with_secrets_preserves_single_job_load_masking_and_team(
    monkeypatch,
):
    """Production secrets path loads JobSubmission once, reuses retry_of_trial_id,
    keeps team_members_enabled, and masks task_log with the run's scrubber."""
    trial = _row()
    job = SimpleNamespace(
        job_id=trial.job_id,
        output_dir="/jobs/j",
        purged_at=None,
        retry_of_trial_id=None,
        source_agent_job_id=None,
        source_agent_provenance=None,
        external_ref=None,
        imported_history=None,
    )
    session = _Session(trial, trial)
    session.get = AsyncMock(return_value=job)
    own = replace(
        _trial({LOG: TEXT, "agent/lead/trajectory.json": "{}"}),
        agent_name="custom-team",
        team_members_enabled=True,
    )
    locate = AsyncMock(side_effect=[own, None])
    monkeypatch.setattr(ta, "_locate_job_trial", locate)
    monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))
    scrub_fn = lambda text: text.replace(SECRET, "[masked-secret]")  # noqa: E731
    build = AsyncMock(return_value=scrub_fn)
    monkeypatch.setattr(ta, "build_run_scrubber_for_job", build)

    resolved = await ta.resolve_trial_artifacts(
        cast(Any, session),
        READER,
        trial.trial_id,
        secrets=cast(Any, object()),
        task_storage=cast(Any, object()),
    )
    assert resolved is not None
    assert session.get.await_count == 1
    assert session.scalar.await_count == 2
    assert resolved.team_members_enabled is True
    assert resolved.task_log == LOG
    build.assert_awaited_once()
    read = ta.read_artifact(resolved, LOG)
    assert (
        read is not None and "[masked-secret]" in read.text and SECRET not in read.text
    )


@pytest.mark.parametrize("regraded", [False, True], ids=["the-run", "its-regrade"])
async def test_a_run_graded_on_its_own_machine_shows_the_log_its_agent_left(
    monkeypatch, regraded
):
    """The grader's folder holds the agents' files and no log, which stays in the agent
    phase's tree; every bucket opened for it is released."""
    ran, regrade = _row(), _row()
    walk = AsyncMock(
        return_value={
            regrade.trial_id: RegradeRoot(trial=ran, source_agent_job_id=None)
        }
    )
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    own, agent = (SimpleNamespace(close=AsyncMock()) for _ in range(2))
    shown = regrade if regraded else ran
    copied = {"agent/lead/trajectory.json": "{}"}
    resolved, _named = await _resolved(
        monkeypatch,
        _Session(regrade, regrade, ran, job_row=(ran.trial_id, None, None, None))
        if regraded
        else _Session(ran, ran),
        shown,
        {
            ran.trial_id: _trial(copied),
            shown.trial_id: _trial(copied, reference=cast(Any, own)),
        },
        {ran.trial_id: _trial({**copied, LOG: TEXT}, reference=cast(Any, agent))},
        task_storage=cast(Any, object()),
    )
    names = [row.name for row in ta.artifact_page(resolved, "", False)[0]]
    assert sorted(names) == ["agent/lead/trajectory.json", LOG]
    read = ta.read_artifact(resolved, LOG)
    assert read is not None and "planner  says  Start." in read.text
    await resolved.aclose()
    own.close.assert_awaited_once()
    agent.close.assert_awaited_once()


async def test_unexpected_second_tree_error_still_releases_the_first_bucket(
    monkeypatch,
):
    """An unexpected second-tree failure still aborts and releases the first client."""
    graded, regrade = _row(), _row()
    monkeypatch.setattr(
        "ge_api.services.regrade.resolve_regrade_roots",
        AsyncMock(
            return_value={
                regrade.trial_id: RegradeRoot(trial=graded, source_agent_job_id=None)
            }
        ),
    )
    held = SimpleNamespace(close=AsyncMock())
    own = _trial({}, reference=cast(Any, held))
    monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))
    monkeypatch.setattr(
        ta,
        "locate_trial_artifacts",
        AsyncMock(side_effect=[own, RuntimeError("unexpected boom")]),
    )
    with pytest.raises(RuntimeError, match="unexpected boom"):
        await ta.resolve_trial_artifacts(
            cast(
                Any,
                _Session(
                    regrade,
                    regrade,
                    graded,
                    job_row=(graded.trial_id, None, None, None),
                ),
            ),
            READER,
            regrade.trial_id,
            secrets=None,
            task_storage=cast(Any, object()),
        )
    held.close.assert_awaited_once()


def _job_session(trial: Any) -> Any:
    """Mock session returning *trial* and one unpurged direct `JobSubmission`."""
    job = SimpleNamespace(
        job_id=trial.job_id,
        output_dir="/job",
        purged_at=None,
        retry_of_trial_id=None,
        source_agent_job_id=None,
        source_agent_provenance=None,
        external_ref=None,
        imported_history=None,
    )
    sess = _Session(trial, trial)
    sess.get = AsyncMock(return_value=job)
    sess.close = AsyncMock()
    return sess


def _artifact_route_kwargs(trial: Any) -> dict[str, Any]:
    """Common dependency kwargs for direct calls into `routers/trials.py`."""
    return {
        "principal": READER,
        "session": cast(Any, _job_session(trial)),
        "services": cast(Any, SimpleNamespace(secrets=object())),
        "storage": cast(Any, object()),
        "artifact_storage": cast(Any, None),
        "original_artifact_storage": cast(Any, None),
        "lane_outputs": cast(Any, None),
        "trial_id": trial.trial_id,
    }


def _patch_second_tree_outage(
    monkeypatch: pytest.MonkeyPatch,
    make_own: Callable[[], ta.ResolvedTrialArtifacts],
    message: str = "agent tree unavailable",
) -> None:
    """Stub `_locate_job_trial` to return `make_own()` then raise a lane outage."""
    monkeypatch.setattr(
        ta,
        "_locate_job_trial",
        AsyncMock(side_effect=[make_own(), ta.LaneOutputUnavailable(message)]),
    )


async def test_aclose_releases_second_reference_when_first_close_raises_oserror():
    """An OSError closing the primary reference never skips closing `log_run`."""
    first = SimpleNamespace(close=AsyncMock(side_effect=OSError("first close failed")))
    second = SimpleNamespace(close=AsyncMock())
    resolved = _trial(
        {},
        reference=cast(Any, first),
        log_run=_trial({}, reference=cast(Any, second)),
    )
    with pytest.raises(OSError, match="first close failed"):
        await resolved.aclose()
    first.close.assert_awaited_once()
    second.close.assert_awaited_once()

    # Sharing one reference closes it once.
    shared = SimpleNamespace(close=AsyncMock())
    same_ref = _trial(
        {},
        reference=cast(Any, shared),
        log_run=_trial({}, reference=cast(Any, shared)),
    )
    await same_ref.aclose()
    shared.close.assert_awaited_once()


async def test_second_tree_outage_preserves_traces_and_direct_log_503(monkeypatch):
    """A second-tree outage keeps listings and other traces readable without
    wrong-tree fallback, while direct log reads still raise 503 via `main.py`."""
    import httpx
    from fastapi import FastAPI

    from ge_api.deps import (
        get_artifact_storage,
        get_current_user,
        get_lane_output_storage,
        get_object_storage,
        get_original_artifact_storage,
        get_services,
        get_session,
    )
    from ge_api.main import _lane_output_unavailable

    trial = _row()
    own_files = {
        "agent/lead/trajectory.json": '{"steps": []}',
        LOG: "WRONG_OWN_TREE_LOG\n",
    }
    own_close = AsyncMock()

    def _make_own() -> ta.ResolvedTrialArtifacts:
        """Build a fresh primary tree with a tracked `close` mock."""
        return _trial(
            own_files,
            team_members_enabled=True,
            reference=cast(Any, SimpleNamespace(close=own_close)),
        )

    monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))
    monkeypatch.setattr(
        ta,
        "build_run_scrubber_for_job",
        AsyncMock(return_value=lambda text: text),
    )
    monkeypatch.setattr(trials, "_trial_download_transfer", AsyncMock())

    # 1. Direct router calls: task_log=False and task_log=True both list the available
    # trace, never falling back to the wrong tree's same-name log.
    for asked in (False, True):
        _patch_second_tree_outage(monkeypatch, _make_own)
        rows = await trials.list_trial_artifacts(
            **_artifact_route_kwargs(trial),
            response=Response(),
            outputs=False,
            task_log=asked,
        )
        assert [row.name for row in rows] == ["agent/lead/trajectory.json"]

    # Non-log artifact read with task_log=True still succeeds.
    _patch_second_tree_outage(monkeypatch, _make_own)
    lead = await trials.get_trial_artifact(
        **_artifact_route_kwargs(trial),
        name="agent/lead/trajectory.json",
        task_log=True,
    )
    assert isinstance(lead, ta.TrialArtifactContent)
    assert lead.name == "agent/lead/trajectory.json"

    # Direct read (even with empty_if_unavailable=True) and download raise outage.
    for direct_call in (
        lambda: trials.get_trial_artifact(
            **_artifact_route_kwargs(trial),
            name=LOG,
            empty_if_unavailable=True,
            task_log=True,
        ),
        lambda: trials.download_trial_artifact(
            **_artifact_route_kwargs(trial), name=LOG, task_log=True
        ),
    ):
        _patch_second_tree_outage(monkeypatch, _make_own)
        with pytest.raises(ta.LaneOutputUnavailable, match="agent tree unavailable"):
            await direct_call()
    assert own_close.await_count == 5

    # 2. HTTP check via actual main._lane_output_unavailable handler:
    # listing answers 200 with available trace; direct preview & download answer 503.
    app = FastAPI()
    app.add_exception_handler(ta.LaneOutputUnavailable, _lane_output_unavailable)
    app.include_router(trials.router)
    app.dependency_overrides[get_current_user] = lambda: READER
    app.dependency_overrides[get_session] = lambda: _job_session(trial)
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(secrets=object())
    app.dependency_overrides[get_object_storage] = lambda: object()
    app.dependency_overrides[get_artifact_storage] = lambda: None
    app.dependency_overrides[get_original_artifact_storage] = lambda: None
    app.dependency_overrides[get_lane_output_storage] = lambda: None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        _patch_second_tree_outage(monkeypatch, _make_own)
        listed = await client.get(
            f"/trials/{trial.trial_id}/artifacts?outputs=false&task_log=true"
        )
        assert listed.status_code == 200
        assert [row["name"] for row in listed.json()] == ["agent/lead/trajectory.json"]

        for path in (
            f"/trials/{trial.trial_id}/artifacts/{LOG}?empty_if_unavailable=true&task_log=true",
            f"/trials/{trial.trial_id}/artifacts/{LOG}/download?task_log=true",
        ):
            _patch_second_tree_outage(monkeypatch, _make_own)
            res = await client.get(path)
            assert res.status_code == 503
            assert res.json() == {"detail": "agent tree unavailable"}

    # 3. Regrade with secrets=None: second-tree outage preserves regrade traces without
    # falling back to regrade's own same-name log, and direct log read raises outage.
    graded, regrade = _row(), _row()
    monkeypatch.setattr(
        "ge_api.services.regrade.resolve_regrade_roots",
        AsyncMock(
            return_value={
                regrade.trial_id: RegradeRoot(trial=graded, source_agent_job_id=None)
            }
        ),
    )
    monkeypatch.setattr(
        ta,
        "locate_trial_artifacts",
        AsyncMock(
            side_effect=[
                _make_own(),
                ta.LaneOutputUnavailable("graded tree unavailable"),
            ]
        ),
    )
    resolved = await ta.resolve_trial_artifacts(
        cast(
            Any,
            _Session(
                regrade, regrade, graded, job_row=(graded.trial_id, None, None, None)
            ),
        ),
        READER,
        regrade.trial_id,
        secrets=None,
        task_storage=cast(Any, object()),
    )
    assert resolved is not None
    assert [row.name for row in ta.artifact_page(resolved, "", False)[0]] == [
        "agent/lead/trajectory.json"
    ]
    with pytest.raises(ta.LaneOutputUnavailable, match="graded tree unavailable"):
        ta.read_artifact(resolved, LOG)
    with pytest.raises(ta.LaneOutputUnavailable, match="graded tree unavailable"):
        ta.open_artifact_download(resolved, LOG)
    await resolved.aclose()


async def test_second_tree_outage_preserves_artifact_collisions(monkeypatch):
    """During a second-tree outage, a task naming `agent/trajectory.json` keeps that
    trajectory readable, while naming an `agent-transcript` raises the outage."""
    trial = _row()
    own_files = {
        "agent/trajectory.json": '{"steps": []}',
        "agent/goose.txt": "raw agent output\n",
    }

    async def _resolve_for(named_log: str) -> ta.ResolvedTrialArtifacts:
        """Resolve *trial* with *named_log* while the optional second tree fails."""
        monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=named_log))
        monkeypatch.setattr(
            ta,
            "locate_trial_artifacts",
            AsyncMock(
                side_effect=[
                    _trial(own_files),
                    ta.LaneOutputUnavailable("agent tree unavailable"),
                ]
            ),
        )
        found = await ta.resolve_trial_artifacts(
            cast(Any, _Session(trial, trial)),
            READER,
            trial.trial_id,
            secrets=None,
            task_storage=cast(Any, object()),
        )
        assert found is not None
        return found

    # Trajectory collision stays served as agent-trajectory.
    traj_resolved = await _resolve_for("agent/trajectory.json")
    traj = ta.read_artifact(traj_resolved, "agent/trajectory.json")
    assert traj is not None and traj.kind == "agent-trajectory"

    # Raw agent-transcript collision raises outage instead of serving wrong tree.
    raw_resolved = await _resolve_for("agent/goose.txt")
    with pytest.raises(ta.LaneOutputUnavailable, match="agent tree unavailable"):
        ta.read_artifact(raw_resolved, "agent/goose.txt")


async def test_primary_lookup_and_masking_failures_still_fail_closed(monkeypatch):
    """Primary tree outages and masking failures remain 503 and close every handle."""
    trial = _row()
    monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))

    async def _resolve_via_router() -> Any:
        """Call `trials._resolve_trial_artifacts` with secrets and task_storage."""
        return await trials._resolve_trial_artifacts(
            cast(Any, _job_session(trial)),
            READER,
            cast(Any, None),
            cast(Any, None),
            trial.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )

    # 1. Primary tree outage stays HTTP 503.
    monkeypatch.setattr(
        ta,
        "_locate_job_trial",
        AsyncMock(side_effect=ta.LaneOutputUnavailable("primary tree down")),
    )
    with pytest.raises(HTTPException) as primary_err:
        await _resolve_via_router()
    assert primary_err.value.status_code == 503
    assert "primary tree down" in str(primary_err.value.detail)

    # 2. Masking failure (scrubber None) fails closed with 503 and closes BOTH handles.
    close_own, close_agent = AsyncMock(), AsyncMock()
    monkeypatch.setattr(
        ta,
        "_locate_job_trial",
        AsyncMock(
            side_effect=[
                _trial({}, reference=cast(Any, SimpleNamespace(close=close_own))),
                _trial({}, reference=cast(Any, SimpleNamespace(close=close_agent))),
            ]
        ),
    )
    monkeypatch.setattr(ta, "build_run_scrubber_for_job", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as mask_err:
        await _resolve_via_router()
    assert mask_err.value.status_code == 503
    close_own.assert_awaited_once()
    close_agent.assert_awaited_once()

    # 3. Masking failure during a second-tree outage still fails closed (503).
    own_closed = AsyncMock()
    _patch_second_tree_outage(
        monkeypatch,
        lambda: _trial({}, reference=cast(Any, SimpleNamespace(close=own_closed))),
    )
    with pytest.raises(HTTPException) as mask_outage_err:
        await _resolve_via_router()
    assert mask_outage_err.value.status_code == 503
    assert "credentials cannot be masked" in str(mask_outage_err.value.detail)
    own_closed.assert_awaited_once()


@pytest.mark.parametrize("asked", [True, False])
async def test_the_list_the_read_and_the_download_take_the_same_flag(
    monkeypatch, asked
):
    """A listed log that a read did not know would open as a 404; without the flag no
    open page, `se` or MCP tool meets a kind it does not know."""
    storage = object()
    given: list[Any] = []

    async def found(*_args: Any, task_storage: Any = None, **_options: Any) -> Any:
        """The resolve and its access check have their own tests."""
        given.append(task_storage)
        return _trial({LOG: TEXT}, task_log=LOG if task_storage else None)

    monkeypatch.setattr(trials, "_resolve_trial_artifacts", found)
    monkeypatch.setattr(trials, "_trial_download_transfer", AsyncMock())
    common: dict[str, Any] = {
        "principal": None,
        "session": None,
        "services": SimpleNamespace(secrets=None),
        "storage": storage,
        "artifact_storage": None,
        "original_artifact_storage": None,
        "lane_outputs": None,
        "trial_id": uuid4(),
        "task_log": asked,
    }
    rows = await trials.list_trial_artifacts(
        **common, response=Response(), outputs=False
    )
    assert [(row.name, row.kind) for row in rows] == [(LOG, "task-log")] * asked
    if asked:
        content = await trials.get_trial_artifact(**common, name=LOG)
        assert isinstance(content, ta.TrialArtifactContent)
        assert content.kind == "task-log"
        download = await trials.download_trial_artifact(**common, name=LOG)
        assert download.media_type == "text/plain"
    else:
        for read in (trials.get_trial_artifact, trials.download_trial_artifact):
            with pytest.raises(HTTPException) as refused:
                await read(**common, name=LOG)
            assert refused.value.status_code == 404
    assert given == [storage if asked else None] * 3


class _RecordingStorage:
    """In-memory layered storage recording every digest opened."""

    def __init__(
        self, blobs: dict[str, bytes], *, fail_digests: set[str] | None = None
    ) -> None:
        """Hold *blobs* and optional *fail_digests* that raise an outage."""
        self.blobs = blobs
        self.fail_digests = fail_digests or set()
        self.opened_digests: list[str] = []
        self.closes = 0

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Return up to *max_bytes* of *digest* or raise absent/outage."""
        self.opened_digests.append(digest)
        if digest in self.fail_digests:
            raise OSError("source bucket unreachable")
        if digest not in self.blobs:
            raise FileNotFoundError(digest)
        return self.blobs[digest][:max_bytes]

    def open_reader(self, digest: str, **_options: Any) -> Any:
        """Open a reader on *digest* and record the read."""
        import io

        self.opened_digests.append(digest)
        return io.BytesIO(self.blobs[digest])

    def read_range(self, digest: str, start: int, end: int) -> bytes:
        """Read inclusive byte range from *digest* and record the read."""
        self.opened_digests.append(digest)
        return self.blobs[digest][start : end + 1]

    async def close(self) -> None:
        """Record a handle close."""
        self.closes += 1


def _pack_layered(
    job_id: Any,
    trial_name: str,
    files: dict[str, str],
    *,
    job_files: dict[str, str] | None = None,
) -> tuple[str, dict[str, bytes]]:
    """Build a valid layer manifest digest and blob map for one job trial."""
    from ge_core.layer_manifest import encode_layer_manifest

    blobs: dict[str, bytes] = {}
    entries: list[LayerEntry] = []
    for rel, body_text in files.items():
        body = body_text.encode()
        digest = digest_bytes(body)
        blobs[digest] = body
        entries.append(
            LayerEntry(
                path=f"jobs/{job_id}/{trial_name}/{rel}",
                digest=digest,
                size=len(body),
            )
        )
    for rel, body_text in (job_files or {}).items():
        body = body_text.encode()
        digest = digest_bytes(body)
        blobs[digest] = body
        entries.append(
            LayerEntry(
                path=f"jobs/{job_id}/{rel}",
                digest=digest,
                size=len(body),
            )
        )
    manifest = encode_layer_manifest(entries)
    manifest_digest = digest_bytes(manifest)
    blobs[manifest_digest] = manifest
    return manifest_digest, blobs


class _SqlRetrySession:
    """Offline session evaluating compiled PostgreSQL ACL and lookup queries."""

    def __init__(
        self,
        *,
        principal: Principal,
        trials_by_id: dict[Any, Any],
        jobs_by_id: dict[Any, Any],
        tasks_by_id: dict[Any, Any],
        phases_by_job: dict[Any, list[tuple[str, str | None]]],
        readable_jobs: set[Any],
    ) -> None:
        """Store in-memory rows and per-principal non-board readable job ids."""
        self.principal = principal
        self.trials_by_id = trials_by_id
        self.jobs_by_id = jobs_by_id
        self.tasks_by_id = tasks_by_id
        self.phases_by_job = phases_by_job
        self.readable_jobs = readable_jobs
        self.sql_log: list[str] = []
        self.get_job_calls = 0
        self.execute_job_calls = 0
        self.close = AsyncMock()

    def _compile(self, stmt: Any) -> tuple[str, dict[str, Any]]:
        """Compile *stmt* to PostgreSQL SQL and bound parameters."""
        from sqlalchemy.dialects import postgresql

        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.sql_log.append(sql)
        return sql, dict(compiled.params)

    def _trial_allowed(self, row: Any, *, non_board: bool) -> bool:
        """Evaluate trial/job privacy (`owner_only`) and non-board log ACL."""
        job = self.jobs_by_id.get(row.job_id)
        if job is None:
            return False
        is_owner = row.submitted_by == self.principal.user_id
        if (row.owner_only or job.owner_only) and not is_owner:
            return False
        if not non_board:
            return True
        if self.principal.is_admin:
            return True
        return row.job_id in self.readable_jobs

    async def get(self, model: Any, pk: Any, **_options: Any) -> Any:
        """Return the stored JobSubmission or Task row for *pk*."""
        name = getattr(model, "__name__", "")
        if name == "JobSubmission":
            self.get_job_calls += 1
            return self.jobs_by_id.get(pk)
        if name == "Task":
            return self.tasks_by_id.get(pk)
        return None

    async def scalar(self, stmt: Any) -> Any:
        """Evaluate single-column and Trial ACL SELECT statements."""
        sql, params = self._compile(stmt)
        if "FROM trial_team_members" in sql:
            return False
        if "SELECT job_submissions.imported_history" in sql:
            job = self.jobs_by_id.get(params["job_id_1"])
            return None if job is None else job.imported_history
        if "SELECT job_submissions.retry_of_trial_id" in sql:
            job = self.jobs_by_id.get(params["job_id_1"])
            return None if job is None else job.retry_of_trial_id
        if "SELECT job_submissions.source_agent_provenance" in sql:
            job = self.jobs_by_id.get(params["job_id_1"])
            return None if job is None else job.source_agent_provenance
        if "FROM trials" in sql:
            trial_id = params.get("trial_id_1")
            row = self.trials_by_id.get(trial_id)
            if row is None:
                return None
            # Only enforce `trials.job_id =` when the statement actually filters it.
            if "trials.job_id = %(job_id_1)s" in sql and row.job_id != params.get(
                "job_id_1"
            ):
                return None
            non_board = "FROM trials JOIN job_submissions" in sql
            return row if self._trial_allowed(row, non_board=non_board) else None
        raise AssertionError(f"unexpected scalar query: {sql}")

    async def execute(self, stmt: Any) -> Any:
        """Evaluate JobProviderPhase and JobSubmission multi-column lookups."""
        sql, params = self._compile(stmt)
        if "FROM job_provider_phases" in sql:
            rows = list(self.phases_by_job.get(params["job_id_1"], []))
            return SimpleNamespace(tuples=lambda: iter(rows))
        if "FROM job_submissions" in sql:
            self.execute_job_calls += 1
            job = self.jobs_by_id.get(params["job_id_1"])
            if job is None:
                return SimpleNamespace(one_or_none=lambda: None)
            tuple_row = (
                job.retry_of_trial_id,
                job.source_agent_job_id,
                job.source_agent_provenance,
                job.external_ref,
            )
            return SimpleNamespace(one_or_none=lambda: tuple_row)
        raise AssertionError(f"unexpected execute query: {sql}")


SRC_AGENT_LOG = (
    f"10:00:01  planner  says  Agent phase start.\n"
    f"10:00:02  builder  runs  echo {SECRET}\n"
)
SRC_ROOT_LOG = (
    f"10:00:01  planner  says  Root phase start.\n"
    f"10:00:02  builder  runs  echo {SECRET}\n"
)
GRADER_DECOY_LOG = "GRADER_DECOY_LOG\n"


def _retry_fixture(
    monkeypatch: pytest.MonkeyPatch,
    *,
    principal: Principal,
    retry_owner_only: bool = False,
    source_owner_only: bool = False,
    source_readable: bool = True,
    retry_readable: bool = True,
    source_trial_exists: bool = True,
    source_trial_wrong_job: bool = False,
    provenance: Any = "valid",
    retry_of_trial_id: Any = None,
    source_agent_job_id_mode: str = "source",
    include_retry_external_ref: bool = True,
    source_storage_mode: str = "agent-and-root",
    manual_atop_auto: bool = False,
    manual_cyclic: bool = False,
    manual_scrubber_matches: bool = True,
    manual_own_provenance: Any = "same",
    retry_task_declares_log: bool = False,
) -> dict[str, Any]:
    """Assemble distinct-phase source, retry, storage, and SQL session fixtures."""
    import json

    src_job_id, retry_job_id = uuid4(), uuid4()
    src_trial_id, retry_trial_id = uuid4(), uuid4()
    other_job_id = uuid4()
    src_task_id, retry_task_id = uuid4(), uuid4()
    owner_id = "owner"
    src_owner_id = owner_id if source_readable and not source_owner_only else "other"
    retry_owner_id = owner_id if retry_readable and not retry_owner_only else "other"

    src_agent_files = {
        LOG: SRC_AGENT_LOG,
        "agent/lead/trajectory.json": '{"src_phase": "agent"}',
    }
    src_root_files = {
        LOG: SRC_ROOT_LOG,
        "agent/lead/trajectory.json": '{"src_phase": "root"}',
    }
    src_agent_digest, src_blobs = _pack_layered(src_job_id, "trial-a", src_agent_files)
    src_root_digest, src_root_blobs = _pack_layered(
        src_job_id, "trial-a", src_root_files
    )
    output_manifest = json.dumps(
        [
            {
                "type": "file",
                "status": "ok",
                "destination": "artifacts/report.txt",
            }
        ]
    )
    grader_files = {
        LOG: GRADER_DECOY_LOG,
        "agent/lead/trajectory.json": '{"steps": [{"message": "grader-copy"}]}',
        "verifier/reward-details.json": '{"reward": 1.0}',
        "artifacts/manifest.json": output_manifest,
        "artifacts/report.txt": "GRADER_OUTPUT_REPORT\n",
    }
    grader_digest, grader_blobs = _pack_layered(
        retry_job_id,
        "trial-retry",
        grader_files,
        job_files={"harbor.log": "RETRY_GRADER_HARBOR_LOG\n"},
    )
    src_agent_log_digest = digest_bytes(SRC_AGENT_LOG.encode())
    src_root_log_digest = digest_bytes(SRC_ROOT_LOG.encode())
    grader_log_digest = digest_bytes(GRADER_DECOY_LOG.encode())
    assert len({src_agent_digest, src_root_digest, grader_digest}) == 3
    assert len({src_agent_log_digest, src_root_log_digest, grader_log_digest}) == 3

    all_blobs = {**grader_blobs}
    fail_digests: set[str] = set()
    if source_storage_mode == "agent-and-root":
        all_blobs.update(src_blobs)
        all_blobs.update(src_root_blobs)
    elif source_storage_mode == "root-only":
        all_blobs.update(src_root_blobs)
    elif source_storage_mode == "agent-outage-with-root":
        all_blobs.update(src_root_blobs)
        fail_digests.add(src_agent_digest)
    elif source_storage_mode == "root-outage":
        fail_digests.add(src_root_digest)

    storage = _RecordingStorage(all_blobs, fail_digests=fail_digests)

    if provenance == "valid":
        prov_value: Any = {"outcome": "succeeded", "trial_id": str(src_trial_id)}
    elif provenance == "self":
        prov_value = {"outcome": "succeeded", "trial_id": str(retry_trial_id)}
    else:
        prov_value = provenance

    if source_agent_job_id_mode == "source":
        src_job_ref: Any = src_job_id
    elif source_agent_job_id_mode == "self":
        src_job_ref = retry_job_id
    else:
        src_job_ref = None

    retry_ext_ref = (
        json.dumps(
            {
                "regrade_source_job_id": str(src_job_id),
                "agent": {"output_digest": src_agent_digest},
                "grader": {"output_digest": grader_digest},
            }
        )
        if include_retry_external_ref
        else None
    )

    src_trial = SimpleNamespace(
        trial_id=src_trial_id,
        job_id=other_job_id if source_trial_wrong_job else src_job_id,
        task_id=src_task_id,
        trial_name="trial-a",
        agent_name="team-harness",
        submitted_by=src_owner_id,
        owner_only=source_owner_only,
        harbor_payload=(
            {"config": {"source_trial": {"path": f"/jobs/{src_job_id}/trial-a"}}}
            if source_storage_mode in ("agent-and-root", "agent-outage-with-root")
            else {}
        ),
    )
    retry_trial = SimpleNamespace(
        trial_id=retry_trial_id,
        job_id=retry_job_id,
        task_id=retry_task_id,
        trial_name="trial-retry",
        agent_name="team-harness",
        submitted_by=retry_owner_id,
        owner_only=retry_owner_only,
        harbor_payload={
            "config": {"source_trial": {"path": f"/jobs/{src_job_id}/trial-a"}}
        },
    )

    def _make_job(
        job_id: Any, *, submitted_by: str, owner_only: bool = False, **fields: Any
    ) -> SimpleNamespace:
        """Build a realistic JobSubmission mock with default null lineage fields."""
        defaults: dict[str, Any] = {
            "job_id": job_id,
            "output_dir": f"/missing/{job_id}",
            "environment": "gcpbatch",
            "purged_at": None,
            "submitted_by": submitted_by,
            "owner_only": owner_only,
            "retry_of_trial_id": None,
            "source_agent_job_id": None,
            "source_agent_provenance": None,
            "external_ref": None,
            "harbor_job_config": {},
            "imported_history": None,
        }
        return SimpleNamespace(**(defaults | fields))

    src_job = _make_job(
        src_job_id, submitted_by=src_owner_id, owner_only=source_owner_only
    )
    other_job = _make_job(other_job_id, submitted_by=owner_id)
    retry_job = _make_job(
        retry_job_id,
        submitted_by=retry_owner_id,
        owner_only=retry_owner_only,
        retry_of_trial_id=retry_of_trial_id,
        source_agent_job_id=src_job_ref,
        source_agent_provenance=prov_value,
        external_ref=retry_ext_ref,
    )

    trials_by_id: dict[Any, Any] = {retry_trial_id: retry_trial}
    if source_trial_exists:
        trials_by_id[src_trial_id] = src_trial
    jobs_by_id: dict[Any, Any] = {
        src_job_id: src_job,
        other_job_id: other_job,
        retry_job_id: retry_job,
    }
    phases_by_job: dict[Any, list[tuple[str, str | None]]] = {
        retry_job_id: [("grader", grader_digest)],
        src_job_id: (
            [("agent", src_agent_digest), ("grader", src_root_digest)]
            if source_storage_mode
            in ("agent-and-root", "agent-outage-with-root", "missing")
            else [("grader", src_root_digest)]
            if source_storage_mode in ("root-only", "root-outage")
            else []
        ),
    }
    if source_storage_mode == "missing":
        src_job.output_dir = None

    if manual_atop_auto:
        auto_job_id, auto_trial_id = uuid4(), uuid4()
        auto_trial = SimpleNamespace(
            trial_id=auto_trial_id,
            job_id=auto_job_id,
            task_id=retry_task_id,
            trial_name="trial-auto",
            agent_name="team-harness",
            submitted_by=retry_owner_id,
            owner_only=False,
            harbor_payload={},
        )
        auto_job = _make_job(
            auto_job_id,
            submitted_by=retry_owner_id,
            source_agent_job_id=src_job_id,
            source_agent_provenance=prov_value,
            external_ref=retry_ext_ref,
        )
        trials_by_id[auto_trial_id] = auto_trial
        jobs_by_id[auto_job_id] = auto_job
        retry_job.retry_of_trial_id = auto_trial_id
        retry_job.source_agent_job_id = (
            src_job_id if manual_scrubber_matches else auto_job_id
        )
        retry_job.source_agent_provenance = (
            prov_value if manual_own_provenance == "same" else manual_own_provenance
        )
        monkeypatch.setattr(
            "ge_api.services.regrade.resolve_regrade_roots",
            AsyncMock(
                return_value={
                    retry_trial_id: RegradeRoot(
                        trial=cast(Any, auto_trial),
                        source_agent_job_id=src_job_id,
                        cyclic=manual_cyclic,
                    )
                }
            ),
        )
    elif retry_of_trial_id is not None:
        monkeypatch.setattr(
            "ge_api.services.regrade.resolve_regrade_roots",
            AsyncMock(
                return_value={
                    retry_trial_id: RegradeRoot(
                        trial=cast(Any, src_trial),
                        source_agent_job_id=None,
                        cyclic=manual_cyclic,
                    )
                }
            ),
        )

    tasks_by_id = {
        src_task_id: SimpleNamespace(task_id=src_task_id, archive_digest="sha256:src"),
        retry_task_id: SimpleNamespace(
            task_id=retry_task_id, archive_digest="sha256:retry"
        ),
    }

    async def fake_display(_session: Any, task: Any) -> Any:
        """Original task declares `live_log`; retry task declares only when asked."""
        if task.task_id == src_task_id or retry_task_declares_log:
            return ("", TOML, None)
        return ("", "", None)

    monkeypatch.setattr(
        "ge_api.services.task_display.stored_task_display", fake_display
    )
    scrub_fn = lambda text: text.replace(SECRET, "[masked-secret]")  # noqa: E731
    monkeypatch.setattr(
        ta, "build_run_scrubber_for_job", AsyncMock(return_value=scrub_fn)
    )

    readable_jobs: set[Any] = {other_job_id}
    if retry_readable:
        readable_jobs.add(retry_job_id)
    if source_readable:
        readable_jobs.add(src_job_id)

    session = _SqlRetrySession(
        principal=principal,
        trials_by_id=trials_by_id,
        jobs_by_id=jobs_by_id,
        tasks_by_id=tasks_by_id,
        phases_by_job=phases_by_job,
        readable_jobs=readable_jobs,
    )
    phase_requests: list[tuple[Any, str]] = []

    async def lane_storage(job_row: Any, phase: str) -> Any:
        """Record *(job_id, phase)* and return the recording storage."""
        phase_requests.append((job_row.job_id, phase))
        return storage

    return {
        "session": session,
        "storage": storage,
        "lane_storage": lane_storage,
        "phase_requests": phase_requests,
        "retry_trial": retry_trial,
        "src_trial": src_trial,
        "src_agent_digest": src_agent_digest,
        "src_root_digest": src_root_digest,
        "grader_digest": grader_digest,
        "src_agent_log_digest": src_agent_log_digest,
        "src_root_log_digest": src_root_log_digest,
        "grader_log_digest": grader_log_digest,
    }


def _assert_grader_files_usable(resolved: ta.ResolvedTrialArtifacts) -> None:
    """Confirm retry transcripts, grader logs, verifier, and outputs stay usable."""
    rows, _ = ta.artifact_page(resolved, "", outputs=False)
    names = {row.name for row in rows}
    assert {
        "agent/lead/trajectory.json",
        "harbor.log",
        "verifier/reward-details.json",
    } <= names
    traj = ta.read_artifact(resolved, "agent/lead/trajectory.json")
    assert traj is not None and "grader-copy" in traj.text
    harbor = ta.read_artifact(resolved, "harbor.log")
    assert harbor is not None and "RETRY_GRADER_HARBOR_LOG" in harbor.text
    out_rows, _ = ta.artifact_page(resolved, "", outputs=True)
    assert "artifacts/report.txt" in [row.name for row in out_rows]
    out = ta.read_artifact(resolved, "artifacts/report.txt")
    assert out is not None and "GRADER_OUTPUT_REPORT" in out.text


def _assert_selected_phase_log(
    fx: dict[str, Any],
    resolved: ta.ResolvedTrialArtifacts,
    expected_phase: str,
    *,
    is_retry: bool = True,
) -> None:
    """Assert combined log content, masking, phase requests, and opened digests."""
    assert resolved.task_log == LOG
    rows, _ = ta.artifact_page(resolved, "", outputs=False)
    assert (LOG, "task-log") in [(row.name, row.kind) for row in rows]
    preview = ta.read_artifact(resolved, LOG)
    download = ta.open_artifact_download(resolved, LOG)
    assert preview is not None and download is not None
    whole = "".join(cast(Any, download.chunks))
    opened = fx["storage"].opened_digests
    reqs = fx["phase_requests"]
    src_job_id = fx["src_trial"].job_id
    for body in (preview.text, whole):
        assert "GRADER_DECOY_LOG" not in body
        assert SECRET not in body
        if expected_phase == "agent":
            assert "Agent phase start." in body
            assert "Root phase start." not in body
        else:
            assert "Root phase start." in body
            assert "Agent phase start." not in body
    assert fx["grader_log_digest"] not in opened
    if expected_phase == "agent":
        assert fx["src_agent_digest"] in opened
        assert fx["src_agent_log_digest"] in opened
        assert fx["src_root_log_digest"] not in opened
        assert (src_job_id, "agent") in reqs
        if is_retry:
            assert fx["src_root_digest"] not in opened
            assert (src_job_id, "grader") not in reqs
    else:
        assert fx["src_root_digest"] in opened
        assert fx["src_root_log_digest"] in opened
        assert fx["src_agent_digest"] not in opened
        assert fx["src_agent_log_digest"] not in opened
        assert (src_job_id, "grader") in reqs
        assert (src_job_id, "agent") not in reqs


def _assert_no_source_opened(fx: dict[str, Any]) -> None:
    """Assert neither source phase manifest, source log blob, nor decoy log opened."""
    opened = fx["storage"].opened_digests
    assert fx["src_agent_digest"] not in opened
    assert fx["src_root_digest"] not in opened
    assert fx["src_agent_log_digest"] not in opened
    assert fx["src_root_log_digest"] not in opened
    assert fx["grader_log_digest"] not in opened
    assert all(job_id != fx["src_trial"].job_id for job_id, _ in fx["phase_requests"])


@pytest.mark.parametrize("with_secrets", [False, True], ids=["lookup", "job-supplied"])
@pytest.mark.parametrize("source_mode", ["agent-and-root", "root-only"])
async def test_auto_retry_with_proven_persisted_source_reads_original_log_both_paths(
    monkeypatch, with_secrets, source_mode
):
    """Automatic retry with proven persisted source serves distinct agent or root
    phase log via original task version on both job-supplied and lookup paths."""
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    fx = _retry_fixture(monkeypatch, principal=owner, source_storage_mode=source_mode)
    resolved = await ta.resolve_trial_artifacts(
        cast(Any, fx["session"]),
        owner,
        fx["retry_trial"].trial_id,
        lane_output_storage=fx["lane_storage"],
        secrets=cast(Any, object()) if with_secrets else None,
        task_storage=cast(Any, object()),
    )
    assert resolved is not None
    try:
        expected_phase = "agent" if source_mode == "agent-and-root" else "root"
        _assert_selected_phase_log(fx, resolved, expected_phase)
        _assert_grader_files_usable(resolved)
        acl_queries = [
            q for q in fx["session"].sql_log if "FROM trials JOIN job_submissions" in q
        ]
        assert len(acl_queries) == 2
        for acl_sql in acl_queries:
            assert "trials.trial_id =" in acl_sql
            assert "trials.job_id =" in acl_sql
            assert "trials.owner_only" in acl_sql
            assert "campaign_tasks" not in acl_sql
            assert "campaigns" not in acl_sql
        if with_secrets:
            assert fx["session"].execute_job_calls == 0
        else:
            assert fx["session"].execute_job_calls == 1
    finally:
        await resolved.aclose()


@pytest.mark.parametrize("with_secrets", [False, True], ids=["lookup", "job-supplied"])
@pytest.mark.parametrize(
    ("case", "opts"),
    [
        ("retry-denied", {"retry_readable": False}),
        ("source-denied", {"source_readable": False}),
        (
            "source-owner-only-admin",
            {
                "principal": Principal(user_id="admin", role=Role.ADMIN),
                "source_owner_only": True,
            },
        ),
        (
            "retry-owner-only-admin",
            {
                "principal": Principal(user_id="admin", role=Role.ADMIN),
                "retry_owner_only": True,
            },
        ),
        ("mismatched-source-job-trial-id", {"source_trial_wrong_job": True}),
        ("self-reference", {"source_agent_job_id_mode": "self", "provenance": "self"}),
        ("no-source-trial-row", {"source_trial_exists": False}),
        (
            "unknown-provenance",
            {"provenance": {"outcome": "unknown", "trial_id": str(uuid4())}},
        ),
        (
            "multi-trial-provenance",
            {"provenance": {"outcome": "unknown", "trial_id": None}},
        ),
        (
            "failed-provenance",
            {"provenance": {"outcome": "failed", "trial_id": str(uuid4())}},
        ),
        (
            "external-ref-alone",
            {"source_agent_job_id_mode": "none", "provenance": None},
        ),
    ],
)
async def test_auto_retry_denials_and_mismatches_withhold_log_without_opening_source(
    monkeypatch, with_secrets, case, opts
):
    """Unauthorized, missing, mismatched, unproven, or external_ref-only retries never
    open source storage or serve grader decoys, while keeping grader files usable."""
    principal = opts.get("principal", Principal(user_id="owner", role=Role.CONTRIBUTOR))
    fixture_opts = {k: v for k, v in opts.items() if k != "principal"}
    fx = _retry_fixture(
        monkeypatch,
        principal=principal,
        retry_task_declares_log=True,
        **fixture_opts,
    )
    resolved = await ta.resolve_trial_artifacts(
        cast(Any, fx["session"]),
        principal,
        fx["retry_trial"].trial_id,
        lane_output_storage=fx["lane_storage"],
        secrets=cast(Any, object()) if with_secrets else None,
        task_storage=cast(Any, object()),
    )
    if case == "retry-owner-only-admin":
        assert resolved is None
        _assert_no_source_opened(fx)
        return
    assert resolved is not None
    try:
        assert resolved.task_log is None
        rows, _ = ta.artifact_page(resolved, "", outputs=False)
        assert LOG not in [row.name for row in rows]
        assert ta.read_artifact(resolved, LOG) is None
        assert ta.open_artifact_download(resolved, LOG) is None
        _assert_no_source_opened(fx)
        _assert_grader_files_usable(resolved)
    finally:
        await resolved.aclose()


@pytest.mark.parametrize("with_secrets", [False, True], ids=["lookup", "job-supplied"])
@pytest.mark.parametrize("mode", ["missing", "agent-outage-with-root", "root-outage"])
async def test_auto_retry_missing_or_unavailable_source_storage_keeps_grader_files(
    monkeypatch, with_secrets, mode
):
    """Missing source storage withholds the log without grader substitute; source
    phase outage keeps listings and raises 503 without falling back to another phase."""
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    fx = _retry_fixture(monkeypatch, principal=owner, source_storage_mode=mode)
    resolved = await ta.resolve_trial_artifacts(
        cast(Any, fx["session"]),
        owner,
        fx["retry_trial"].trial_id,
        lane_output_storage=fx["lane_storage"],
        secrets=cast(Any, object()) if with_secrets else None,
        task_storage=cast(Any, object()),
    )
    assert resolved is not None
    try:
        rows, _ = ta.artifact_page(resolved, "", outputs=False)
        assert LOG not in [row.name for row in rows]
        _assert_grader_files_usable(resolved)
        assert fx["grader_log_digest"] not in fx["storage"].opened_digests
        if mode == "missing":
            assert ta.read_artifact(resolved, LOG) is None
            assert ta.open_artifact_download(resolved, LOG) is None
            _assert_no_source_opened(fx)
        else:
            if mode == "agent-outage-with-root":
                assert fx["src_agent_digest"] in fx["storage"].opened_digests
                assert fx["src_root_digest"] not in fx["storage"].opened_digests
                assert fx["src_root_log_digest"] not in fx["storage"].opened_digests
                assert (fx["src_trial"].job_id, "grader") not in fx["phase_requests"]
            else:
                assert fx["src_root_digest"] in fx["storage"].opened_digests
                assert fx["src_agent_digest"] not in fx["storage"].opened_digests
                assert (fx["src_trial"].job_id, "agent") not in fx["phase_requests"]
            with pytest.raises(ta.LaneOutputUnavailable):
                ta.read_artifact(resolved, LOG)
            with pytest.raises(ta.LaneOutputUnavailable):
                ta.open_artifact_download(resolved, LOG)
    finally:
        await resolved.aclose()


@pytest.mark.parametrize("with_secrets", [False, True], ids=["lookup", "job-supplied"])
@pytest.mark.parametrize(
    ("case", "opts", "allowed"),
    [
        ("allowed-agent-and-root", {"source_storage_mode": "agent-and-root"}, True),
        ("allowed-root-only", {"source_storage_mode": "root-only"}, True),
        ("cyclic", {"manual_cyclic": True}, False),
        (
            "scrubber-uncovered",
            {"manual_scrubber_matches": False, "manual_own_provenance": None},
            False,
        ),
        (
            "unproven-root",
            {"provenance": {"outcome": "unknown", "trial_id": str(uuid4())}},
            False,
        ),
        (
            "mismatched-own-provenance",
            {
                "manual_own_provenance": {
                    "outcome": "succeeded",
                    "trial_id": str(uuid4()),
                }
            },
            False,
        ),
        ("source-denied", {"source_readable": False}, False),
    ],
)
async def test_manual_atop_auto_checks_cycle_provenance_scrubber_and_acl(
    monkeypatch, with_secrets, case, opts, allowed
):
    """Manual retry atop automatic retry checks cycle, original provenance, scrubber
    coverage, and source permissions before opening distinct source phase storage."""
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    fx = _retry_fixture(monkeypatch, principal=owner, manual_atop_auto=True, **opts)
    resolved = await ta.resolve_trial_artifacts(
        cast(Any, fx["session"]),
        owner,
        fx["retry_trial"].trial_id,
        lane_output_storage=fx["lane_storage"],
        secrets=cast(Any, object()) if with_secrets else None,
        task_storage=cast(Any, object()),
    )
    assert resolved is not None
    try:
        rows, _ = ta.artifact_page(resolved, "", outputs=False)
        assert (LOG in [row.name for row in rows]) is allowed
        _assert_grader_files_usable(resolved)
        if allowed:
            expected_phase = "root" if case == "allowed-root-only" else "agent"
            _assert_selected_phase_log(fx, resolved, expected_phase)
        else:
            assert ta.read_artifact(resolved, LOG) is None
            _assert_no_source_opened(fx)
    finally:
        await resolved.aclose()


async def test_auto_retry_mismatched_supplied_job_falls_back_to_lookup(monkeypatch):
    """A supplied job whose job_id does not match trial falls back to DB lookup."""
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    fx = _retry_fixture(monkeypatch, principal=owner)
    wrong_job = SimpleNamespace(
        job_id=uuid4(),
        retry_of_trial_id=None,
        source_agent_job_id=None,
        source_agent_provenance=None,
        external_ref=None,
    )
    found = await ta._log_trial(
        cast(Any, fx["session"]), owner, fx["retry_trial"], job=cast(Any, wrong_job)
    )
    assert found is fx["src_trial"]
    assert fx["session"].execute_job_calls == 1


@pytest.mark.parametrize("with_secrets", [False, True], ids=["lookup", "job-supplied"])
@pytest.mark.parametrize(
    "mode",
    [
        "direct-split-vm",
        "direct-root-only",
        "plain-manual-agent-and-root",
        "plain-manual-root-only",
    ],
)
async def test_direct_and_manual_controls_preserved_with_recording_storage(
    monkeypatch, with_secrets, mode
):
    """Direct split-VM/root-only runs and plain manual retries select their distinct
    agent or root phase tree on both caller shapes."""
    import json

    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    if mode.startswith("plain-manual"):
        source_mode = "root-only" if mode.endswith("root-only") else "agent-and-root"
        fx = _retry_fixture(
            monkeypatch,
            principal=owner,
            retry_of_trial_id=uuid4(),
            source_storage_mode=source_mode,
        )
        target_id = fx["retry_trial"].trial_id
        is_retry = True
    else:
        source_mode = "root-only" if mode == "direct-root-only" else "agent-and-root"
        fx = _retry_fixture(
            monkeypatch, principal=owner, source_storage_mode=source_mode
        )
        src_job = fx["session"].jobs_by_id[fx["src_trial"].job_id]
        if source_mode == "agent-and-root":
            src_job.external_ref = json.dumps(
                {"agent": {"output_digest": fx["src_agent_digest"]}}
            )
        target_id = fx["src_trial"].trial_id
        is_retry = False
    resolved = await ta.resolve_trial_artifacts(
        cast(Any, fx["session"]),
        owner,
        target_id,
        lane_output_storage=fx["lane_storage"],
        secrets=cast(Any, object()) if with_secrets else None,
        task_storage=cast(Any, object()),
    )
    assert resolved is not None
    try:
        expected_phase = "root" if source_mode == "root-only" else "agent"
        _assert_selected_phase_log(fx, resolved, expected_phase, is_retry=is_retry)
        if is_retry:
            _assert_grader_files_usable(resolved)
        else:
            traj = ta.read_artifact(resolved, "agent/lead/trajectory.json")
            assert traj is not None and '"src_phase": "root"' in traj.text
            assert (resolved.log_run is None) is (source_mode == "root-only")
    finally:
        await resolved.aclose()
