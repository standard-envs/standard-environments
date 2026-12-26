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
        close=AsyncMock(),
    )
    storage = SimpleNamespace(is_transient=lambda _error: True)
    trial = SimpleNamespace(trial_id=uuid4(), task_id=task_id)
    name = await ta.trial_task_log(
        cast(Any, session), cast(Any, trial), cast(Any, storage)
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


async def test_a_bundle_that_cannot_be_read_leaves_the_other_traces_listed(
    monkeypatch, caplog
):
    """A storage failure names no log, and says so in the API's own log."""
    name, _, _ = await _named(monkeypatch, bundle=OSError("storage is down"))
    assert name is None
    assert "live log" in caplog.text


async def test_a_trial_of_no_stored_task_asks_for_none(monkeypatch):
    """An import whose version is unknown has no name to read."""
    name, get, _ = await _named(monkeypatch, copy=TOML, task_id=None)
    assert name is None
    get.assert_not_awaited()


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
        _Session(trial, None),
        trial,
        {trial.trial_id: _trial({LOG: TEXT})},
        task_storage=cast(Any, object()),
    )
    assert [row.name for row in ta.artifact_page(resolved, "", False)[0]] == [LOG]
    assert named.await_args is not None and named.await_args.args[1] is trial
    walk.assert_not_awaited()


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "not-shared"])
async def test_a_regrade_shows_the_log_of_the_run_it_graded(monkeypatch, readable):
    """Harbor copies no log into a regrade's folder; a graded run its reader may not
    read stays closed. Both buckets are released."""
    graded, regrade = _row(), _row()
    walk = AsyncMock(return_value={regrade.trial_id: SimpleNamespace(trial=graded)})
    monkeypatch.setattr("ge_api.services.regrade.resolve_regrade_roots", walk)
    held = {
        row.trial_id: SimpleNamespace(close=AsyncMock()) for row in (graded, regrade)
    }
    resolved, named = await _resolved(
        monkeypatch,
        _Session(regrade, graded.trial_id, graded if readable else None),
        regrade,
        {
            graded.trial_id: _trial(
                {LOG: TEXT}, reference=cast(Any, held[graded.trial_id])
            ),
            regrade.trial_id: _trial(
                {"agent/lead/trajectory.json": "{}"},
                reference=cast(Any, held[regrade.trial_id]),
            ),
        },
        task_storage=cast(Any, object()),
    )
    names = [row.name for row in ta.artifact_page(resolved, "", False)[0]]
    assert (LOG in names) is readable
    assert (ta.read_artifact(resolved, LOG) is not None) is readable
    # The version that ran names the log, not a newer one the regrade was made for.
    assert named.await_args is not None
    assert named.await_args.args[1] is (graded if readable else regrade)
    await resolved.aclose()
    held[regrade.trial_id].close.assert_awaited_once()
    assert held[graded.trial_id].close.await_count == int(readable)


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
        _Session(regrade, ran.trial_id, ran) if regraded else _Session(ran, None),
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


async def test_a_graded_run_that_cannot_be_read_releases_the_regrades_bucket(
    monkeypatch,
):
    """An outage of the second bucket must not leak the first one's client."""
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
        AsyncMock(side_effect=[own, ta.LaneOutputUnavailable("down")]),
    )
    with pytest.raises(ta.LaneOutputUnavailable):
        await ta.resolve_trial_artifacts(
            cast(Any, _Session(regrade, graded.trial_id, graded)),
            READER,
            regrade.trial_id,
            secrets=None,
            task_storage=cast(Any, object()),
        )
    held.close.assert_awaited_once()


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
