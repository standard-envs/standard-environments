"""STA-1624: the log a trial's version names is one of the trial's artifacts."""

from __future__ import annotations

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
            AsyncMock(return_value={shown.trial_id: SimpleNamespace(trial=orig)}),
        )
    task_row = SimpleNamespace(archive_digest="sha256:a")
    history = {"version": version}
    if not with_secrets:
        answers: list[Any] = [shown, shown]
        if regrade:
            answers.extend([orig.trial_id, orig, history])
        else:
            answers.extend([None, history])
        session = _Session(*answers)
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
    """A session that answers each `scalar` in turn and counts its closes."""

    def __init__(self, *answers: Any) -> None:
        """Queue *answers*."""
        self.scalar = AsyncMock(side_effect=answers)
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
        AsyncMock(return_value={regrade.trial_id: SimpleNamespace(trial=graded)}),
    )

    class _RecordingSession:
        """Session stub recording compiled PostgreSQL statements for `scalar`."""

        def __init__(self, *answers: Any) -> None:
            """Queue *answers* for successive `scalar` calls."""
            self._answers = list(answers)
            self.close = AsyncMock()

        async def scalar(self, stmt: Any) -> Any:
            """Record compiled *stmt* and return the next queued answer."""
            seen_queries.append(str(stmt.compile(dialect=postgresql.dialect())))
            return self._answers.pop(0)

    # Permitted control: both legs authorized -> list, preview, and download succeed.
    permitted_session = _RecordingSession(regrade, regrade, graded.trial_id, graded)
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
        assert "trials.owner_only" in acl_sql
        assert "campaign_tasks" not in acl_sql
        assert "campaigns" not in acl_sql

    # Denial control: regrade readable, graded root denied (campaign-only/private).
    denied_session = _RecordingSession(regrade, regrade, graded.trial_id, None)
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
        _Session(trial, trial, None),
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
    walk = AsyncMock(return_value={regrade.trial_id: SimpleNamespace(trial=graded)})
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    held = {
        row.trial_id: SimpleNamespace(close=AsyncMock()) for row in (graded, regrade)
    }
    answers: list[Any] = [regrade, regrade if regrade_readable else None]
    if regrade_readable:
        answers.extend([graded.trial_id, graded if source_readable else None])
    allowed = regrade_readable and source_readable
    resolved, named = await _resolved(
        monkeypatch,
        _Session(*answers),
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
    walk = AsyncMock(return_value={regrade.trial_id: SimpleNamespace(trial=graded)})
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    own = _trial({LOG: "wrong source", "agent/lead/trajectory.json": "{}"})
    if not with_secrets:
        resolved, _ = await _resolved(
            monkeypatch,
            _Session(regrade, regrade, graded.trial_id, graded),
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
        resolved = await ta.resolve_trial_artifacts(
            cast(Any, session),
            READER,
            regrade.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
        assert resolved is not None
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
            _Session(trial, trial, None),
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
            imported_history=None,
        )
        session = _Session(trial, trial)
        session.get = AsyncMock(return_value=job)
        monkeypatch.setattr(ta, "_locate_job_trial", AsyncMock(side_effect=[own, None]))
        monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))
        monkeypatch.setattr(
            ta, "build_run_scrubber_for_job", AsyncMock(return_value=str)
        )
        resolved = await ta.resolve_trial_artifacts(
            cast(Any, session),
            READER,
            trial.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
        assert resolved is not None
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
    walk = AsyncMock(return_value={regrade.trial_id: SimpleNamespace(trial=ran)})
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    own, agent = (SimpleNamespace(close=AsyncMock()) for _ in range(2))
    shown = regrade if regraded else ran
    copied = {"agent/lead/trajectory.json": "{}"}
    resolved, _named = await _resolved(
        monkeypatch,
        _Session(regrade, regrade, ran.trial_id, ran)
        if regraded
        else _Session(ran, ran, None),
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
        AsyncMock(return_value={regrade.trial_id: SimpleNamespace(trial=graded)}),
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
            cast(Any, _Session(regrade, regrade, graded.trial_id, graded)),
            READER,
            regrade.trial_id,
            secrets=None,
            task_storage=cast(Any, object()),
        )
    held.close.assert_awaited_once()


async def test_aclose_releases_second_reference_when_first_close_raises_oserror():
    """An OSError closing the primary reference never skips closing `log_run`."""
    attempts = [0, 0]

    async def fail_first() -> None:
        attempts[0] += 1
        raise OSError("first close failed")

    async def close_second() -> None:
        attempts[1] += 1

    first = SimpleNamespace(close=fail_first)
    second = SimpleNamespace(close=close_second)
    resolved = _trial(
        {},
        reference=cast(Any, first),
        log_run=_trial({}, reference=cast(Any, second)),
    )
    with pytest.raises(OSError, match="first close failed"):
        await resolved.aclose()
    assert attempts == [1, 1]

    # Sharing one reference closes it once.
    shared_calls = 0

    async def close_shared() -> None:
        nonlocal shared_calls
        shared_calls += 1

    shared = SimpleNamespace(close=close_shared)
    same_ref = _trial(
        {},
        reference=cast(Any, shared),
        log_run=_trial({}, reference=cast(Any, shared)),
    )
    await same_ref.aclose()
    assert shared_calls == 1


async def test_second_tree_outage_preserves_traces_and_direct_log_503(monkeypatch):
    """An optional second-tree LaneOutputUnavailable keeps artifact listings and other
    traces readable without wrong-tree fallback, while direct log reads still raise
    LaneOutputUnavailable (HTTP 503 via `main._lane_output_unavailable`)."""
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
    job = SimpleNamespace(
        job_id=trial.job_id,
        output_dir="/job",
        purged_at=None,
        retry_of_trial_id=None,
        imported_history=None,
    )
    own_files = {
        "agent/lead/trajectory.json": '{"steps": []}',
        LOG: "WRONG_OWN_TREE_LOG\n",
    }
    close_counts = 0

    def _make_own() -> ta.ResolvedTrialArtifacts:
        async def _close() -> None:
            nonlocal close_counts
            close_counts += 1

        return _trial(
            own_files,
            team_members_enabled=True,
            reference=cast(Any, SimpleNamespace(close=_close)),
        )

    def _session_with_job() -> Any:
        sess = _Session(trial, trial)
        sess.get = AsyncMock(return_value=job)
        sess.close = AsyncMock()
        return sess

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
        monkeypatch.setattr(
            ta,
            "_locate_job_trial",
            AsyncMock(
                side_effect=[
                    _make_own(),
                    ta.LaneOutputUnavailable("agent tree unavailable"),
                ]
            ),
        )
        rows = await trials.list_trial_artifacts(
            principal=READER,
            session=cast(Any, _session_with_job()),
            services=cast(Any, SimpleNamespace(secrets=object())),
            storage=cast(Any, object()),
            artifact_storage=cast(Any, None),
            original_artifact_storage=cast(Any, None),
            lane_outputs=cast(Any, None),
            trial_id=trial.trial_id,
            response=Response(),
            outputs=False,
            task_log=asked,
        )
        assert [row.name for row in rows] == ["agent/lead/trajectory.json"]

    # Non-log artifact read with task_log=True still succeeds.
    monkeypatch.setattr(
        ta,
        "_locate_job_trial",
        AsyncMock(
            side_effect=[
                _make_own(),
                ta.LaneOutputUnavailable("agent tree unavailable"),
            ]
        ),
    )
    lead = await trials.get_trial_artifact(
        principal=READER,
        session=cast(Any, _session_with_job()),
        services=cast(Any, SimpleNamespace(secrets=object())),
        storage=cast(Any, object()),
        artifact_storage=cast(Any, None),
        original_artifact_storage=cast(Any, None),
        lane_outputs=cast(Any, None),
        trial_id=trial.trial_id,
        name="agent/lead/trajectory.json",
        task_log=True,
    )
    assert isinstance(lead, ta.TrialArtifactContent)
    assert lead.name == "agent/lead/trajectory.json"

    # Direct read (even with empty_if_unavailable=True) and download raise outage.
    for direct_call in (
        lambda: trials.get_trial_artifact(
            principal=READER,
            session=cast(Any, _session_with_job()),
            services=cast(Any, SimpleNamespace(secrets=object())),
            storage=cast(Any, object()),
            artifact_storage=cast(Any, None),
            original_artifact_storage=cast(Any, None),
            lane_outputs=cast(Any, None),
            trial_id=trial.trial_id,
            name=LOG,
            empty_if_unavailable=True,
            task_log=True,
        ),
        lambda: trials.download_trial_artifact(
            principal=READER,
            session=cast(Any, _session_with_job()),
            services=cast(Any, SimpleNamespace(secrets=object())),
            storage=cast(Any, object()),
            artifact_storage=cast(Any, None),
            original_artifact_storage=cast(Any, None),
            lane_outputs=cast(Any, None),
            trial_id=trial.trial_id,
            name=LOG,
            task_log=True,
        ),
    ):
        monkeypatch.setattr(
            ta,
            "_locate_job_trial",
            AsyncMock(
                side_effect=[
                    _make_own(),
                    ta.LaneOutputUnavailable("agent tree unavailable"),
                ]
            ),
        )
        with pytest.raises(ta.LaneOutputUnavailable, match="agent tree unavailable"):
            await direct_call()
    assert close_counts == 5

    # 2. HTTP check via actual main._lane_output_unavailable handler:
    # listing answers 200 with available trace; direct preview & download answer 503.
    app = FastAPI()
    app.add_exception_handler(ta.LaneOutputUnavailable, _lane_output_unavailable)
    app.include_router(trials.router)
    app.dependency_overrides[get_current_user] = lambda: READER
    app.dependency_overrides[get_session] = _session_with_job
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(secrets=object())
    app.dependency_overrides[get_object_storage] = lambda: object()
    app.dependency_overrides[get_artifact_storage] = lambda: None
    app.dependency_overrides[get_original_artifact_storage] = lambda: None
    app.dependency_overrides[get_lane_output_storage] = lambda: None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        monkeypatch.setattr(
            ta,
            "_locate_job_trial",
            AsyncMock(
                side_effect=[
                    _make_own(),
                    ta.LaneOutputUnavailable("agent tree unavailable"),
                ]
            ),
        )
        listed = await client.get(
            f"/trials/{trial.trial_id}/artifacts?outputs=false&task_log=true"
        )
        assert listed.status_code == 200
        assert [row["name"] for row in listed.json()] == ["agent/lead/trajectory.json"]

        for path in (
            f"/trials/{trial.trial_id}/artifacts/{LOG}?empty_if_unavailable=true&task_log=true",
            f"/trials/{trial.trial_id}/artifacts/{LOG}/download?task_log=true",
        ):
            monkeypatch.setattr(
                ta,
                "_locate_job_trial",
                AsyncMock(
                    side_effect=[
                        _make_own(),
                        ta.LaneOutputUnavailable("agent tree unavailable"),
                    ]
                ),
            )
            res = await client.get(path)
            assert res.status_code == 503
            assert res.json() == {"detail": "agent tree unavailable"}

    # 3. Regrade with secrets=None: second-tree outage preserves regrade traces without
    # falling back to regrade's own same-name log, and direct log read raises outage.
    graded, regrade = _row(), _row()
    monkeypatch.setattr(
        "ge_api.services.regrade.resolve_regrade_roots",
        AsyncMock(return_value={regrade.trial_id: SimpleNamespace(trial=graded)}),
    )
    regrade_own = _make_own()
    monkeypatch.setattr(
        ta,
        "locate_trial_artifacts",
        AsyncMock(
            side_effect=[
                regrade_own,
                ta.LaneOutputUnavailable("graded tree unavailable"),
            ]
        ),
    )
    resolved = await ta.resolve_trial_artifacts(
        cast(Any, _Session(regrade, regrade, graded.trial_id, graded)),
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
            cast(Any, _Session(trial, trial, None)),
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
    job = SimpleNamespace(
        job_id=trial.job_id,
        output_dir="/job",
        purged_at=None,
        retry_of_trial_id=None,
        imported_history=None,
    )

    def _session_with_job() -> Any:
        sess = _Session(trial, trial)
        sess.get = AsyncMock(return_value=job)
        sess.close = AsyncMock()
        return sess

    monkeypatch.setattr(ta, "trial_task_log", AsyncMock(return_value=LOG))

    # 1. Primary tree outage stays HTTP 503.
    monkeypatch.setattr(
        ta,
        "_locate_job_trial",
        AsyncMock(side_effect=ta.LaneOutputUnavailable("primary tree down")),
    )
    with pytest.raises(HTTPException) as primary_err:
        await trials._resolve_trial_artifacts(
            cast(Any, _session_with_job()),
            READER,
            cast(Any, None),
            cast(Any, None),
            trial.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
    assert primary_err.value.status_code == 503
    assert "primary tree down" in str(primary_err.value.detail)

    # 2. Masking failure (scrubber None) fails closed with 503 and closes BOTH handles.
    attempts = [0, 0]

    async def close_own() -> None:
        attempts[0] += 1

    async def close_agent() -> None:
        attempts[1] += 1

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
        await trials._resolve_trial_artifacts(
            cast(Any, _session_with_job()),
            READER,
            cast(Any, None),
            cast(Any, None),
            trial.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
    assert mask_err.value.status_code == 503
    assert attempts == [1, 1]

    # 3. Masking failure during a second-tree outage still fails closed (503).
    own_closed = AsyncMock()
    monkeypatch.setattr(
        ta,
        "_locate_job_trial",
        AsyncMock(
            side_effect=[
                _trial({}, reference=cast(Any, SimpleNamespace(close=own_closed))),
                ta.LaneOutputUnavailable("agent tree unavailable"),
            ]
        ),
    )
    with pytest.raises(HTTPException) as mask_outage_err:
        await trials._resolve_trial_artifacts(
            cast(Any, _session_with_job()),
            READER,
            cast(Any, None),
            cast(Any, None),
            trial.trial_id,
            secrets=cast(Any, object()),
            task_storage=cast(Any, object()),
        )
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
