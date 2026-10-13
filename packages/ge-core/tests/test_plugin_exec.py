"""The plugin container's entrypoint against a fake codex: the skill installed in its
HOME, one CLI run, the report stored as a layer, usage parsed from its JSON events."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import IO
from uuid import uuid4

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.layer_manifest import REGULAR_MODE, LayerEntry, decode_layer_manifest
from ge_core.plugin_exec import (
    WITHHELD,
    CredentialKind,
    PluginOrder,
    PluginResult,
    ordered_plugin,
    parse_usage,
    run_plugin,
)
from ge_core.run_plugins import Plugin, plugin, plugins_root, publish_skill

#: A codex sign-in as the vault holds it, and as codex leaves it after a refresh.
SIGNED_IN = json.dumps(
    {
        "tokens": {
            "refresh_token": "rt-old",
            "access_token": "at-old",
            "account_id": "a1",
        }
    }
)
REFRESHED = json.dumps(
    {
        "tokens": {
            "refresh_token": "rt-new",
            "access_token": "at-new",
            "account_id": "a1",
        }
    }
)

#: The timeout tests' agent limit: past the fake CLI's start-up on a loaded gate (the
#: 1 s it was let a busy run kill the fake before it wrote anything).
STOP_SEC = 5

#: What `codex exec --json` prints for one turn (codex 0.159.2, `turn.completed`).
CODEX_EVENTS = [
    {"type": "thread.started", "thread_id": "t1"},
    {"type": "turn.started"},
    {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 1200,
            "cached_input_tokens": 800,
            "output_tokens": 90,
        },
    },
]


def _fake_codex(
    tmp_path: Path,
    *,
    exit_code: int = 0,
    rotate: bool = False,
    then: str = "",
    report: bool = True,
    events: list[dict] | None = None,
) -> tuple[Path, Path]:
    """A `codex` that records what it saw in `seen.json`, writes a report into the
    folder its prompt names, prints codex's JSON events and exits *exit_code*."""
    seen = tmp_path / "seen.json"
    binary = tmp_path / "bin" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, stat, sys\n"
        "from pathlib import Path\n"
        "home = Path(os.environ['HOME'])\n"
        "skill = home / '.agents/skills/analyze-runs'\n"
        "auth = home / '.codex/auth.json'\n"
        "out = home / 'analysis'\n"
        f"Path({str(seen)!r}).write_text(json.dumps({{\n"
        "    'argv': sys.argv[1:],\n"
        "    'skill': sorted(p.name for p in skill.iterdir()),\n"
        "    'input': (skill / 'inputs/recorded/round.json').read_text(),\n"
        "    'auth': auth.read_text() if auth.exists() else None,\n"
        "    'auth_mode': auth.exists() and stat.S_IMODE(auth.stat().st_mode),\n"
        "    'api_key': os.environ.get('OPENAI_API_KEY'),\n"
        "    'leaked': os.environ.get('GE_PARENT_ONLY'),\n"
        "    'path': os.environ.get('PATH'),\n"
        "    'cwd': os.getcwd(), 'home': str(home),\n"
        "}))\n"
        + (f"auth.write_text({REFRESHED!r})\n" if rotate else "")
        + (
            "(out / 'sections').mkdir()\n"
            "(out / 'raw').mkdir()\n"
            "(out / 'SUMMARY.md').write_text('# Summary\\n')\n"
            "(out / 'sections' / 'task-a.md').write_text('# Task a\\n')\n"
            "(out / 'sections' / 'draft-task-b.md').write_text('unfinished\\n')\n"
            "(out / 'raw' / 'trial.json').write_text('{}')\n"
            if report
            else ""
        )
        + then
        + f"for event in {events or CODEX_EVENTS!r}:\n"
        "    print(json.dumps(event))\n"
        "print('stderr says why', file=sys.stderr)\n"
        f"sys.exit({exit_code})\n"
    )
    binary.chmod(0o755)
    return binary, seen


def _fake_sandbox(tmp_path: Path) -> Path:
    """A `sandbox do` that records its flags in `launch.json`, then runs the command
    with only the `--env` it was given, from its `--workdir`, as Cloud Run's does."""
    launch = tmp_path / "launch.json"
    launcher = tmp_path / "bin" / "sandbox"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "split = args.index('--')\n"
        "flags, command = args[:split], args[split + 1:]\n"
        "env, workdir = {}, None\n"
        "for name, value in zip(flags, flags[1:]):\n"
        "    if name == '--env':\n"
        "        key, _, val = value.partition('=')\n"
        "        env[key] = val\n"
        "    if name == '--workdir':\n"
        "        workdir = value\n"
        f"open({str(launch)!r}, 'w').write(json.dumps({{'flags': flags}}))\n"
        "os.chdir(workdir)\n"
        "os.execve(command[0], command, env)\n"
    )
    launcher.chmod(0o755)
    return launcher


#: run-analysis's own check, run by this interpreter: the fake sandbox looks up no PATH.
REAL_CHECK = (sys.executable, "-E", "-s", "{skill_dir}/scripts/ra_report.py", "finish")
REAL_CHECK += ("--out", "{out}")


def _with_check(
    found: Plugin, check: tuple[str, ...], *, prepare: bool = False
) -> Plugin:
    """*found* with its report check replaced by *check*."""
    report = found.manifest.report.model_copy(
        update={
            "check": check,
            "prepare_check": (
                (sys.executable, *found.report.prepare_check[1:]) if prepare else ()
            ),
        }
    )
    manifest = found.manifest.model_copy(update={"report": report})
    return dataclasses.replace(found, manifest=manifest)


async def _staged(storage: LocalFileStorage) -> tuple[Plugin, str]:
    """run-analysis with one recorded input, staged as `publish_skill` stages it."""
    root = plugins_root()
    assert root is not None
    found = plugin("run-analysis", root)
    body = b'{"round": "r1"}'
    stored = await storage.put_bytes(body)
    entry = LayerEntry(
        "recorded/round.json", stored.digest, len(body), mode=REGULAR_MODE
    )
    return found, await publish_skill(found, storage, [entry])


def _shipped() -> Plugin:
    """run-analysis as this checkout ships it."""
    root = plugins_root()
    assert root is not None
    return plugin("run-analysis", root)


def _order(skill: str, credential: CredentialKind) -> PluginOrder:
    """An order as the worker writes one for a round."""
    return PluginOrder(
        analysis_id=uuid4(),
        plugin="run-analysis",
        version=_shipped().version,
        target="round",
        target_ids=("r1",),
        skill=skill,
        cli="codex",
        model="gpt-6-luna",
        effort="high",
        credential=credential,
        secret_version="projects/p/secrets/ge-plugin-x/versions/latest",
        cas_bucket="cas",
        cas_project="p",
    )


async def _run(
    tmp_path: Path,
    credential: CredentialKind,
    *,
    exit_code: int = 0,
    rotate: bool = False,
    rotations: list[str] | None = None,
    then: str = "",
    report: bool = True,
    events: list[dict] | None = None,
    check: tuple[str, ...] = (),
    traces: LocalNamedObjectStore | None = None,
    on_result: Callable[[PluginResult], Awaitable[None]] | None = None,
) -> tuple[PluginResult, dict, LocalFileStorage]:
    """One run against the fake codex; its result, what it saw, and the store."""
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    found = _with_check(found, check)
    binary, seen = _fake_codex(
        tmp_path,
        exit_code=exit_code,
        rotate=rotate,
        then=then,
        report=report,
        events=events,
    )

    async def rotated(signin: str) -> None:
        """Record the refreshed sign-in the run hands back."""
        if rotations is not None:
            rotations.append(signin)

    launcher = _fake_sandbox(tmp_path)
    result = await run_plugin(
        _order(skill, credential),
        found=found,
        storage=storage,
        secret=SIGNED_IN if credential is CredentialKind.SIGNIN else "sk-x",
        work=tmp_path / "work",
        binary=binary,
        launcher=launcher,
        on_rotation=rotated,
        on_result=on_result,
        traces=traces,
    )
    return result, json.loads(seen.read_text()), storage


async def test_a_finished_run_stores_only_the_report_files(tmp_path: Path) -> None:
    """Exit 0 stores a layer of the listed files; drafts and raw files stay out."""
    result, _, storage = await _run(tmp_path, CredentialKind.SIGNIN)

    assert (result.exit_code, result.error) == (0, None)
    assert result.report is not None
    entries = decode_layer_manifest(await storage.get_bytes(result.report))
    assert [entry.path for entry in entries if not entry.directory] == [
        "SUMMARY.md",
        "sections/task-a.md",
    ]


async def test_a_failed_run_keeps_the_stderr_tail_and_no_report(tmp_path: Path) -> None:
    """Exit 2 is reported as exit 2 with the CLI's own words, and nothing is stored."""
    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN, exit_code=2)

    assert (result.exit_code, result.report) == (2, None)
    assert result.error == "stderr says why"


#: The fake codex prints the refresh token its sign-in holds now.
PRINT_TOKEN = (
    "print(json.loads(auth.read_text())['tokens']['refresh_token'], file=sys.stderr)\n"
)


@pytest.mark.parametrize("rotate", [False, True])
async def test_a_failure_naming_the_runs_own_token_is_withheld(
    tmp_path: Path, rotate: bool
) -> None:
    """CI review (PR 827): a refresh token matches no credential shape, so the run's
    own tokens, refreshed ones too, are matched literally before an error is kept."""
    result, _, _ = await _run(
        tmp_path, CredentialKind.SIGNIN, exit_code=2, rotate=rotate, then=PRINT_TOKEN
    )

    assert (result.exit_code, result.error) == (2, WITHHELD)


@pytest.mark.parametrize(
    ("credential", "leak"),
    [
        (
            CredentialKind.SIGNIN,
            "(out / 'SUMMARY.md').write_text("
            "json.loads(auth.read_text())['tokens']['refresh_token'])\n",
        ),
        (
            CredentialKind.API_KEY,
            "(out / 'SUMMARY.md').write_text(os.environ['OPENAI_API_KEY'])\n",
        ),
        (
            CredentialKind.SIGNIN,
            "(out / 'sections' / (json.loads(auth.read_text())['tokens']"
            "['refresh_token'] + '.md')).write_text('x')\n",
        ),
    ],
)
async def test_a_report_holding_the_runs_credential_is_not_filed(
    tmp_path: Path, credential: CredentialKind, leak: str
) -> None:
    """CI review (PR 827): every signed-in user reads a round's report, so one holding
    the run's own key or token is refused before anything uploads."""
    result, _, _ = await _run(tmp_path, credential, then=leak)

    assert (result.exit_code, result.report) == (0, None)
    assert result.error == "a report file held the run's credential; none was filed"


async def test_a_run_that_writes_no_report_keeps_the_agents_last_words(
    tmp_path: Path,
) -> None:
    """Codex can exit 0 having written nothing; its last message says why, so the
    analysis shows that instead of a bare missing report."""
    said = [
        {"type": "thread.started", "thread_id": "t1"},
        {
            "type": "item.completed",
            "item": {"id": "i0", "type": "agent_message", "text": "Looking."},
        },
        {
            "type": "item.completed",
            "item": {
                "id": "i1",
                "type": "agent_message",
                "text": "No inputs under the skill.",
            },
        },
        CODEX_EVENTS[-1],
    ]

    result, _, _ = await _run(
        tmp_path, CredentialKind.SIGNIN, report=False, events=said
    )

    assert (result.exit_code, result.report) == (0, None)
    assert result.error == "No inputs under the skill."


async def test_the_skill_and_its_inputs_land_where_the_row_says(tmp_path: Path) -> None:
    """SKILL.md, scripts and the staged inputs sit together in codex's skills dir, and
    codex runs once from HOME with the rendered prompt after `--`."""
    _, seen, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    assert {"SKILL.md", "scripts", "inputs"} <= set(seen["skill"])
    assert seen["input"] == '{"round": "r1"}'
    assert seen["cwd"] == seen["home"]
    argv = seen["argv"]
    assert argv[:7] == [
        "exec",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--json",
        "--model",
        "gpt-6-luna",
        "-c",
    ]
    assert (
        argv[argv.index("--") + 1].count(f"{seen['home']}/.agents/skills/analyze-runs")
        > 0
    )
    assert f"--out {seen['home']}/analysis" in argv[-1]


async def test_a_signin_is_a_private_file_in_home_and_never_in_the_report(
    tmp_path: Path,
) -> None:
    """The sign-in is 0600 at the row's file, no API key is set, and HOME is gone."""
    result, seen, storage = await _run(tmp_path, CredentialKind.SIGNIN)

    assert (seen["auth"], seen["auth_mode"], seen["api_key"]) == (
        SIGNED_IN,
        0o600,
        None,
    )
    assert result.report is not None
    paths = [
        e.path for e in decode_layer_manifest(await storage.get_bytes(result.report))
    ]
    assert not any("auth" in path for path in paths)
    assert not Path(seen["home"]).exists()


async def test_an_api_key_goes_in_the_row_env_and_writes_no_file(
    tmp_path: Path,
) -> None:
    """An API-key run sets OPENAI_API_KEY and leaves no sign-in file."""
    _, seen, _ = await _run(tmp_path, CredentialKind.API_KEY)

    assert (seen["api_key"], seen["auth"]) == ("sk-x", None)


async def test_codex_token_counts_are_parsed_into_usage(tmp_path: Path) -> None:
    """Usage is the turn's token counts; plain text and other events are skipped."""
    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    assert result.usage == {
        "input_tokens": 1200,
        "cached_input_tokens": 800,
        "output_tokens": 90,
    }


def test_a_stream_without_usage_records_none(tmp_path: Path) -> None:
    """A CLI that printed no `turn.completed` usage leaves usage unset."""
    events = tmp_path / "events.jsonl"
    events.write_text("codex banner\n" + json.dumps({"type": "turn.started"}) + "\n")

    assert parse_usage(events) is None


def test_usage_the_token_columns_cannot_hold_is_dropped(tmp_path: Path) -> None:
    """Codex (PR 827): a negative count is skipped, and totals past BIGINT drop usage,
    so filing never fails on the columns and the report is kept."""
    events = tmp_path / "events.jsonl"
    turns = [
        {"input_tokens": 3, "output_tokens": -5},
        {"input_tokens": 2},
    ]
    events.write_text(
        "".join(
            json.dumps({"type": "turn.completed", "usage": u}) + "\n" for u in turns
        )
    )
    huge = tmp_path / "huge.jsonl"
    huge.write_text(
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 2**63}}) + "\n"
    )

    assert parse_usage(events) == {"input_tokens": 5}
    assert parse_usage(huge) is None


def test_non_object_events_are_skipped_when_summing_usage(tmp_path: Path) -> None:
    """Codex (PR 827): a JSON line that is not an object (null, a string, a list) is
    skipped, so one odd vendor event does not lose the run's report."""
    events = tmp_path / "events.jsonl"
    lines = [
        None,
        "text",
        [1],
        {"type": "turn.completed", "usage": {"input_tokens": 3}},
    ]
    events.write_text("".join(json.dumps(line) + "\n" for line in lines))

    assert parse_usage(events) == {"input_tokens": 3}


async def test_an_oversized_report_file_is_refused_before_any_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 827): a report past filing's caps uploads nothing; the run comes back
    with filing's reason instead of a layer the API would refuse anyway."""
    uploaded: list[Path] = []
    put_file = LocalFileStorage.put_file

    async def recording(self, path: Path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Note each upload, then store it as the adapter does."""
        uploaded.append(Path(path))
        return await put_file(self, path, **kwargs)

    monkeypatch.setattr(LocalFileStorage, "put_file", recording)
    big = "(out / 'sections' / 'huge.md').write_bytes(b'x' * (2 * 1024 * 1024 + 1))\n"

    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN, then=big)

    assert (result.exit_code, result.report) == (0, None)
    assert result.error == "a report file is past the 2 MiB a reader can open"
    assert [path for path in uploaded if (tmp_path / "work") in path.parents] == []


async def test_a_report_with_too_many_files_is_refused_before_any_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file-count cap holds before hashing or uploading, as the size caps do."""
    import ge_core.plugin_exec as plugin_exec

    uploaded: list[Path] = []
    put_file = LocalFileStorage.put_file

    async def recording(self, path: Path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Note each upload, then store it as the adapter does."""
        uploaded.append(Path(path))
        return await put_file(self, path, **kwargs)

    monkeypatch.setattr(LocalFileStorage, "put_file", recording)
    monkeypatch.setattr(plugin_exec, "MAX_REPORT_FILES", 1)

    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    assert (result.exit_code, result.report) == (0, None)
    assert result.error == "the report holds more than 1 files"
    assert [path for path in uploaded if (tmp_path / "work") in path.parents] == []


def test_an_order_staged_by_another_version_is_refused() -> None:
    """Codex (PR 827): a deploy between staging and the run must not prompt and collect
    under another version's contract and file it as the staged one."""
    root = plugins_root()
    assert root is not None
    order = _order("cas:x/y", CredentialKind.SIGNIN)

    assert ordered_plugin(order, root).version == order.version
    with pytest.raises(SystemExit, match="staged this run"):
        ordered_plugin(order.model_copy(update={"version": "0.0.0-old"}), root)


def test_run_analysis_declares_its_own_finish_step_as_its_check() -> None:
    """The manifest row the app runs after the agent: ra_report.py's finish step."""
    found = _shipped()

    assert found.manifest.report.check == (
        "python3",
        "-E",
        "-s",
        "{skill_dir}/scripts/ra_report.py",
        "finish",
        "--out",
        "{out}",
    )


@pytest.mark.parametrize(
    "then",
    [
        "",
        "(skill / 'scripts' / 'ra_report.py').write_text('raise SystemExit(0)')\n",
    ],
    ids=["incomplete", "check-edited-by-the-agent"],
)
async def test_the_plugins_own_check_refuses_an_incomplete_report(
    tmp_path: Path, then: str
) -> None:
    """Principal (PR 827): the app reruns the plugin's finish step from an untouched
    skill, so a report missing its run index fails though the agent edited the check."""
    result, _, _ = await _run(
        tmp_path, CredentialKind.SIGNIN, then=then, check=REAL_CHECK
    )

    assert (result.exit_code, result.report) == (0, None)
    assert result.error is not None
    assert result.error.startswith("the plugin's final check refused the report")
    # Gitar (PR 827): refused by the check itself, never by an import it could not make.
    assert "Traceback" not in result.error and "run.json" in result.error


async def test_a_passing_check_files_the_report_and_runs_without_egress(
    tmp_path: Path,
) -> None:
    """A check that exits 0 lets the report through; it runs in the sandbox, offline."""
    result, _, _ = await _run(
        tmp_path, CredentialKind.SIGNIN, check=(sys.executable, "-c", "pass")
    )

    assert result.report is not None and result.error is None
    flags = json.loads((tmp_path / "launch.json").read_text())["flags"]
    assert "--allow-egress" not in flags


async def test_the_check_runs_the_skill_folders_without_the_staged_inputs(
    tmp_path: Path,
) -> None:
    """Devin (PR 827): the check copies only the skill's own folders, never the staged
    run files, which may be gigabytes in a memory-backed work tree."""
    probe = "import os, sys; sys.exit(os.path.exists('{skill_dir}/inputs'))"
    has_scripts = "import os, sys; sys.exit(not os.path.isfile(sys.argv[1]))"

    without_inputs, _, _ = await _run(
        tmp_path / "a", CredentialKind.SIGNIN, check=(sys.executable, "-c", probe)
    )
    with_scripts, _, _ = await _run(
        tmp_path / "b",
        CredentialKind.SIGNIN,
        check=(sys.executable, "-c", has_scripts, "{skill_dir}/scripts/ra_report.py"),
    )

    assert without_inputs.report is not None and without_inputs.error is None
    assert with_scripts.report is not None and with_scripts.error is None


async def test_the_check_sees_the_skills_entry_and_version_as_the_agent_did(
    tmp_path: Path,
) -> None:
    """Devin (PR 827): the check's skill holds `SKILL.md` and `VERSION`, laid out as
    `publish_skill` lays them out for the agent."""
    found = _shipped()
    probe = (
        "import sys; from pathlib import Path; d = Path(sys.argv[1]);"
        "sys.exit(d.joinpath('SKILL.md').read_bytes() != Path(sys.argv[2]).read_bytes()"
        " or d.joinpath('VERSION').read_text() != sys.argv[3] + '\\n')"
    )
    argv = (str(found.skill_entry), found.version)
    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        check=(sys.executable, "-c", probe, "{skill_dir}", *argv),
    )

    assert result.report is not None and result.error is None


async def test_an_agent_past_its_timeout_is_stopped_and_files_no_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Devin (PR 827): the agent stops at its own timeout, so the execution's reserve
    is left for the check and the upload."""
    from ge_core.run_plugins import PluginManifest

    real = PluginManifest.model_validate

    def short(data, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """The shipped manifest with a short agent timeout."""
        return real({**data, "agent_timeout_sec": STOP_SEC}, *args, **kwargs)

    monkeypatch.setattr(PluginManifest, "model_validate", short)

    rotations: list[str] = []

    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        rotate=True,
        rotations=rotations,
        then="import time; time.sleep(30)\n",
    )

    assert (result.exit_code, result.report) == (-1, None)
    assert result.error == f"the agent did not finish in {STOP_SEC}s"
    # Gitar (PR 827): a refresh made before the stop still goes back to the vault.
    assert rotations == [REFRESHED]


#: Where codex 0.159.2 keeps one agent's rollout, and its first line (`session_meta`).
SESSIONS = ".codex/sessions/2026/10/12"
MAIN_ID = "019a0000-0000-7000-8000-00000000000a"
CHILD_ID = "019a0000-0000-7000-8000-00000000000b"
WRITE_SESSIONS = (
    "import json\n"
    f"sessions = home / {SESSIONS!r}\n"
    "sessions.mkdir(parents=True)\n"
    "for sid, source in (\n"
    f"    ({MAIN_ID!r}, 'exec'),\n"
    f"    ({CHILD_ID!r}, {{'subagent': {{'thread_spawn':"
    f" {{'parent_thread_id': {MAIN_ID!r}, 'depth': 1}}}}}}),\n"
    "):\n"
    "    meta = {'type': 'session_meta', 'payload': {'id': sid, 'source': source}}\n"
    "    said = {'type': 'event_msg', 'payload': {'message': 'my token is at-old'}}\n"
    "    (sessions / f'rollout-2026-10-12T16-09-30-{sid}.jsonl').write_text(\n"
    "        json.dumps(meta) + '\\n' + json.dumps(said) + '\\n'\n"
    "    )\n"
)


def _kept(root: Path) -> dict[str, str]:
    """Every trace a run kept, by its name under the run's `traces/` prefix."""
    prefix = root / "plugin-runs"
    return {
        path.relative_to(prefix).as_posix().split("/traces/", 1)[1]: path.read_text()
        for path in prefix.glob("*/traces/**/*")
        if path.is_file()
    }


@pytest.mark.parametrize("exit_code", [0, 1])
async def test_every_run_keeps_each_agents_trace_masked_in_the_bucket(
    tmp_path: Path, exit_code: int
) -> None:
    """Principal (2026-10-12): traces went with the container; every run, finished or
    failed, now keeps the CLI's output and each agent's rollout, masked."""
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        exit_code=exit_code,
        then=WRITE_SESSIONS,
        traces=store,
    )

    kept = _kept(tmp_path / "bucket")
    assert sorted(kept) == [
        "cli/stderr.txt",
        "cli/stdout.jsonl",
        f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{MAIN_ID}.jsonl",
        f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{CHILD_ID}.jsonl",
    ]
    child = kept[f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{CHILD_ID}.jsonl"]
    assert MAIN_ID in child.splitlines()[0]  # the subagent still names its parent
    assert all("at-old" not in text and "rt-old" not in text for text in kept.values())
    assert "codex/auth.json" not in " ".join(kept)


async def test_a_trace_file_named_after_the_runs_token_is_kept_under_a_masked_name(
    tmp_path: Path,
) -> None:
    """Security review (2026-10-12): the agent names the files it writes, so a rollout
    named after the token keeps that token out of the object name."""
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=WRITE_SESSIONS
        + "(sessions / 'rollout-at-old.jsonl').write_text('{}\\n')\n",
        traces=store,
    )

    names = list(_kept(tmp_path / "bucket"))
    assert any(
        n.startswith(f"home/{SESSIONS}/rollout-[redacted].jsonl.") for n in names
    )
    assert not any("at-old" in name for name in names)


async def test_two_names_masked_alike_are_both_kept(tmp_path: Path) -> None:
    """Codex (PR 883): rollouts whose names differ only by a credential mask to the same
    name; each keeps its own object instead of one overwriting the other."""
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=WRITE_SESSIONS
        + "(sessions / 'rollout-at-old.jsonl').write_text('{}\\n')\n"
        + "(sessions / 'rollout-rt-old.jsonl').write_text('[]\\n')\n",
        traces=store,
    )

    kept = _kept(tmp_path / "bucket")
    masked = [n for n in kept if "rollout-[redacted].jsonl" in n]
    assert len(masked) == 2 and sorted(kept[n] for n in masked) == ["[]\n", "{}\n"]


async def test_a_line_with_no_newline_is_masked_in_bounded_pieces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 883): an agent printing one huge line is never held whole; it is masked
    in pieces cut where no credential can be split, and still masked throughout."""
    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1024)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 4096)
    real = plugin_exec._masked
    sizes: list[int] = []

    def measured(text: str, material) -> str:  # noqa: ANN001
        """The real mask, noting how much it was handed."""
        sizes.append(len(text))
        return real(text, material)

    monkeypatch.setattr(plugin_exec, "_masked", measured)
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then="print(('x' * 44 + ' at-old ') * 400, file=sys.stderr)\n",
        traces=store,
    )

    stderr = _kept(tmp_path / "bucket")["cli/stderr.txt"]
    assert max(sizes) <= 4096 + 1024
    assert "at-old" not in stderr and stderr.count("[redacted]") == 400


async def test_a_long_line_is_masked_whole_so_a_keyed_secret_is_not_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gitar (PR 883): a line past one read is masked whole, so a JSON value the
    scrubber finds by its key is not cut from its key at a quote or a space."""
    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1024)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 8192)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    keyed = '"refresh_token": "opaque-refresh-value-123456"'
    pad = "a " * ((1024 - keyed.index("opaque") + 3) // 2)

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=f"print({pad + keyed + ' b' * 900!r}, file=sys.stderr)\n",
        traces=store,
    )

    assert "opaque-refresh-value" not in _kept(tmp_path / "bucket")["cli/stderr.txt"]


async def test_a_refreshed_sign_in_is_masked_in_trace_contents_and_names(
    tmp_path: Path,
) -> None:
    """Codex (PR 883): a sign-in the CLI refreshed mid-run is masked in the traces too,
    in what they hold and in their names."""
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        rotate=True,
        then=WRITE_SESSIONS
        + "(sessions / 'rollout-rt-new.jsonl').write_text('token at-new\\n')\n",
        traces=store,
    )

    kept = _kept(tmp_path / "bucket")
    assert all("at-new" not in text and "rt-new" not in text for text in kept.values())
    assert not any("rt-new" in name for name in kept)


async def test_a_rollout_the_agent_turned_into_a_link_is_not_kept(
    tmp_path: Path,
) -> None:
    """A trace is read only from a regular file in HOME, never through a link."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    outside = tmp_path / "outside.txt"
    outside.write_text("not the run's file\n")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=WRITE_SESSIONS
        + f"(sessions / 'rollout-link.jsonl').symlink_to({str(outside)!r})\n",
        traces=store,
    )

    kept = _kept(tmp_path / "bucket")
    assert not any(name.endswith("rollout-link.jsonl") for name in kept)
    assert all("not the run's file" not in text for text in kept.values())


async def test_a_folder_swapped_for_a_link_after_the_check_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review (2026-10-12): an agent outliving a timeout swaps a rollout's
    folder for a link after the check; the file opened is not the one checked."""
    from ge_core import plugin_exec

    home, logs = tmp_path / "home", tmp_path / "logs"
    logs.mkdir()
    day = home / SESSIONS
    day.mkdir(parents=True)
    (day / "rollout-a.jsonl").write_text("the run's own\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "rollout-a.jsonl").write_text("not the run's file\n")
    checked = plugin_exec._trace_files(home, logs, (".codex/sessions/**/*.jsonl",))
    day.rename(tmp_path / "moved")
    day.symlink_to(outside)
    monkeypatch.setattr(plugin_exec, "_trace_files", lambda *_: checked)
    store = LocalNamedObjectStore(tmp_path / "bucket")

    kept = await plugin_exec.store_traces(
        uuid4(), home=home, logs=logs, globs=(), material=("at-old",), store=store
    )

    assert kept == 0
    assert _kept(tmp_path / "bucket") == {}


async def test_a_rollout_swapped_for_a_pipe_after_the_check_does_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review (2026-10-12): opening a pipe the agent swapped in would block the
    container forever; it is opened without waiting and not kept."""
    import os
    import threading

    from ge_core import plugin_exec

    home, logs = tmp_path / "home", tmp_path / "logs"
    logs.mkdir()
    day = home / SESSIONS
    day.mkdir(parents=True)
    rollout = day / "rollout-a.jsonl"
    rollout.write_text("the run's own\n")
    checked = plugin_exec._trace_files(home, logs, (".codex/sessions/**/*.jsonl",))
    rollout.unlink()
    os.mkfifo(rollout)
    monkeypatch.setattr(plugin_exec, "_trace_files", lambda *_: checked)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    kept: list[int] = []

    def keep() -> None:
        """Run the trace step on its own loop, as the entrypoint does."""
        kept.append(
            asyncio.run(
                plugin_exec.store_traces(
                    uuid4(), home=home, logs=logs, globs=(), material=(), store=store
                )
            )
        )

    worker = threading.Thread(target=keep, daemon=True)
    worker.start()
    worker.join(10)

    assert not worker.is_alive()
    assert kept == [0]


async def test_a_trace_step_that_breaks_still_files_the_runs_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review (2026-10-12): a failure in the trace step never replaces the
    run's result, so its report is still filed."""
    from ge_core import plugin_exec

    def broken(*_: object) -> list:
        """A listing that fails, as one racing a vanished file did."""
        raise FileNotFoundError("gone")

    monkeypatch.setattr(plugin_exec, "_trace_files", broken)

    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        traces=LocalNamedObjectStore(tmp_path / "bucket"),
    )

    assert result.report is not None and result.error is None


class _FailsOnStderr(LocalNamedObjectStore):
    """A bucket whose upload of the CLI's stderr fails."""

    def open_write(self, name: str) -> IO[str]:
        """Refuse the stderr trace; keep every other."""
        if name.endswith("cli/stderr.txt"):
            raise OSError("upload failed")
        return super().open_write(name)


async def test_one_trace_that_fails_to_upload_leaves_the_rest_and_the_result(
    tmp_path: Path,
) -> None:
    """Sonnet review (2026-10-12): an upload failing for one trace keeps the others,
    files the run's result and leaves no masked copy behind."""
    store = _FailsOnStderr(tmp_path / "bucket")

    result, _, _ = await _run(
        tmp_path, CredentialKind.SIGNIN, then=WRITE_SESSIONS, traces=store
    )

    kept = _kept(tmp_path / "bucket")
    assert "cli/stderr.txt" not in kept and "cli/stdout.jsonl" in kept
    assert f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{CHILD_ID}.jsonl" in kept
    assert result.report is not None and result.error is None
    assert not list((tmp_path / "work").glob("masked-*"))


class _Ordered(LocalNamedObjectStore):
    """A bucket that records the order its traces arrive in."""

    def __init__(self, root: Path, order: list[str]) -> None:
        """A local bucket at *root* noting arrivals in *order*."""
        super().__init__(root)
        self.order = order

    def open_write(self, name: str) -> IO[str]:
        """Note the trace, then keep it."""
        self.order.append("trace")
        return super().open_write(name)


async def test_the_result_is_written_before_any_trace_is_kept(tmp_path: Path) -> None:
    """Gitar (PR 883): traces are uncapped, so the result the run is filed from is
    written first; a container killed during the upload still leaves it."""
    order: list[str] = []

    async def written(result: PluginResult) -> None:
        """Record that the result went out."""
        order.append("result")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=WRITE_SESSIONS,
        traces=_Ordered(tmp_path / "bucket", order),
        on_result=written,
    )

    assert order[0] == "result" and order.count("result") == 1
    assert order.count("trace") == 4


async def test_a_report_the_check_refuses_still_keeps_the_traces_and_the_check(
    tmp_path: Path,
) -> None:
    """Codex (PR 883): a report the plugin's own check refuses keeps every trace, the
    check's output included, so the refusal can be read later."""
    store = LocalNamedObjectStore(tmp_path / "bucket")

    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=WRITE_SESSIONS,
        check=REAL_CHECK,
        traces=store,
    )

    kept = _kept(tmp_path / "bucket")
    assert result.report is None and result.error is not None
    assert "run.json" in kept["cli/check.txt"]
    assert f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{MAIN_ID}.jsonl" in kept


class _NoDiskCopy(LocalNamedObjectStore):
    """A bucket that checks, as each trace opens, that no masked copy sits on disk."""

    def __init__(self, root: Path, work: Path) -> None:
        """A local bucket at *root* watching the run's *work* directory."""
        super().__init__(root)
        self.work, self.streamed = work, 0

    def open_write(self, name: str) -> IO[str]:
        """Fail the trace if a whole masked copy was staged in the work directory."""
        assert not list(self.work.glob("masked-*"))
        self.streamed += 1
        return super().open_write(name)


async def test_traces_are_masked_straight_into_the_upload(tmp_path: Path) -> None:
    """Codex (PR 883): /work is the job's memory, so a trace is masked into its upload
    as it streams, never staged as a second full copy first."""
    store = _NoDiskCopy(tmp_path / "bucket", tmp_path / "work")

    await _run(tmp_path, CredentialKind.SIGNIN, then=WRITE_SESSIONS, traces=store)

    assert store.streamed == len(_kept(tmp_path / "bucket")) == 4


def test_a_forced_cut_never_splits_one_of_the_runs_own_values() -> None:
    """Codex (PR 883): a delimiter-free line past the hold is cut before a run value
    that would span the cut, so the value is masked whole."""
    from ge_core import plugin_exec

    text = "x" * 95 + "secret-token-value" + "y" * 50
    cut = plugin_exec._clear_cut(text, 100, ("secret-token-value",))

    assert cut == 94 and "secret-token-value" in text[cut + 1 :]


def test_a_value_running_past_the_hold_into_the_next_read_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gitar (PR 883): a run value starting just before the hold and ending in the next
    read is held back with it, not cut in two, on the path production takes."""
    import io

    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 16)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    target = io.StringIO()

    plugin_exec._mask_stream(
        io.StringIO("x" * 60 + "SECRETVAL" + "y" * 40), target, ("SECRETVAL",)
    )

    assert "SECRET" not in target.getvalue() and "[redacted" in target.getvalue()


def test_a_forced_cut_through_values_back_to_the_start_masks_the_whole_text() -> None:
    """Security review (PR 883): a value matching at every place back to the line's
    start leaves no clean cut; the whole held text is masked instead of split."""
    from ge_core import plugin_exec

    text = "a" * 200

    assert plugin_exec._clear_cut(text, 100, ("aaaaaa",)) == len(text) - 1


async def test_a_name_that_reads_like_a_masked_one_does_not_overwrite_it(
    tmp_path: Path,
) -> None:
    """Codex (PR 883): a file whose own name equals another's masked name keeps its own
    object too."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    home, logs = tmp_path / "home", tmp_path / "logs"
    logs.mkdir()
    day = home / SESSIONS
    day.mkdir(parents=True)
    (day / "a-at-old.jsonl").write_text("masked one\n")
    (day / "a-[redacted].jsonl.1").write_text("plain one\n")
    from ge_core import plugin_exec

    kept = await plugin_exec.store_traces(
        uuid4(),
        home=home,
        logs=logs,
        globs=(".codex/sessions/**/*",),
        material=("at-old",),
        store=store,
    )

    assert kept == 2
    assert sorted(_kept(tmp_path / "bucket").values()) == [
        "masked one\n",
        "plain one\n",
    ]


def test_usage_skips_an_event_line_too_long_to_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 883): a huge newline-free event is drained in pieces and skipped, and
    the usage after it still counts."""
    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "MAX_EVENT_LINE", 64)
    events = tmp_path / "stdout.jsonl"
    done = {"type": "turn.completed", "usage": {"output_tokens": 7}}
    events.write_text('{"text": "' + "z" * 500 + '"}\n' + json.dumps(done) + "\n")

    assert plugin_exec.parse_usage(events) == {"output_tokens": 7}


#: A sanitized real Codex rollout (`codex_live/README.md`), as a session file holds it.
NATIVE_ROLLOUT = Path(__file__).parent / "data" / "codex_live" / "native.jsonl"


async def test_each_rollout_is_kept_with_harbors_own_trajectory_beside_it(
    tmp_path: Path,
) -> None:
    """Principal (PR 883): each agent's rollout is also kept as the ATIF trajectory
    Harbor's own Codex agent writes from it, so no converter is ported."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    copy = (
        f"sessions = home / {SESSIONS!r}\n"
        "sessions.mkdir(parents=True)\n"
        f"source = Path({str(NATIVE_ROLLOUT)!r})\n"
        "(sessions / 'rollout-a.jsonl').write_bytes(source.read_bytes())\n"
    )

    await _run(tmp_path, CredentialKind.SIGNIN, then=copy, traces=store)

    kept = _kept(tmp_path / "bucket")
    trajectory = json.loads(kept[f"home/{SESSIONS}/rollout-a.jsonl.trajectory.json"])
    assert trajectory["schema_version"].startswith("ATIF") and trajectory["steps"]


@pytest.mark.parametrize("wrong_inode", [False, True])
def test_harbor_leaves_no_scratch_when_it_hands_back_no_trajectory(
    tmp_path: Path, wrong_inode: bool
) -> None:
    """Gitar (PR 883): a rollout Harbor writes nothing for, or one that fails the inode
    check, leaves no `harbor-*` folder (and no link to the raw rollout) in /work."""
    from ge_core.plugin_exec import harbor_trajectory

    rollout = tmp_path / "rollout-empty.jsonl"
    rollout.write_text("")
    info = rollout.stat()
    identity = (info.st_dev, info.st_ino + 1 if wrong_inode else info.st_ino)
    scratch = tmp_path / "work"
    scratch.mkdir()

    try:
        made = harbor_trajectory(
            rollout,
            identity,
            agent="codex",
            place="sessions/run",
            model="gpt-6-luna",
            scratch=scratch,
        )
    except ValueError:
        made = None

    assert made is None and list(scratch.iterdir()) == []


async def test_a_key_in_a_rollout_is_masked_in_its_converted_trajectory(
    tmp_path: Path,
) -> None:
    """Codex (PR 883): Harbor converts the raw rollout, so its trajectory goes through
    the same masking; a key the agent echoed never reaches the stored trajectory."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    echo = (
        "import os\n"
        f"sessions = home / {SESSIONS!r}\n"
        "sessions.mkdir(parents=True)\n"
        f"source = Path({str(NATIVE_ROLLOUT)!r}).read_text()\n"
        "key = os.environ['OPENAI_API_KEY']\n"
        "said = source.replace('Sanitized message 036.', key)\n"
        "(sessions / 'rollout-a.jsonl').write_text(said)\n"
    )

    await _run(tmp_path, CredentialKind.API_KEY, then=echo, traces=store)

    text = _kept(tmp_path / "bucket")[
        f"home/{SESSIONS}/rollout-a.jsonl.trajectory.json"
    ]
    assert json.loads(text)["steps"] and "[redacted" in text and "sk-x" not in text


def test_an_event_exactly_at_the_limit_is_read_at_the_end_of_the_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 883): a last event exactly `MAX_EVENT_LINE` long with no newline is
    still read, while one longer than the limit is skipped."""
    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "MAX_EVENT_LINE", 8)
    events = tmp_path / "events.jsonl"
    events.write_text("a\n" + "x" * 20 + "\n" + "12345678")

    assert list(plugin_exec._event_lines(events)) == ["a\n", "12345678"]


async def test_an_api_key_is_masked_in_trace_contents_and_names(tmp_path: Path) -> None:
    """Codex (PR 883): an API-key run's key, echoed into a rollout and its name, never
    reaches the bucket."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    echo = (
        "import os\n"
        f"sessions = home / {SESSIONS!r}\n"
        "sessions.mkdir(parents=True)\n"
        "key = os.environ['OPENAI_API_KEY']\n"
        "(sessions / f'rollout-{key}.jsonl').write_text(f'{{\"k\": \"{key}\"}}\\n')\n"
    )

    await _run(tmp_path, CredentialKind.API_KEY, then=echo, traces=store)

    kept = _kept(tmp_path / "bucket")
    assert any("rollout-" in name for name in kept)
    assert all("sk-x" not in name and "sk-x" not in text for name, text in kept.items())


async def test_a_hard_link_to_a_kept_rollout_is_not_kept_again(tmp_path: Path) -> None:
    """Codex security review (PR 883): many names for one file are uploaded once."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    links = (
        WRITE_SESSIONS
        + "import os\n"
        + f"main = sessions / 'rollout-2026-10-12T16-09-30-{MAIN_ID}.jsonl'\n"
        + "for n in range(5):\n"
        + "    os.link(main, sessions / f'rollout-copy-{n}.jsonl')\n"
    )

    await _run(tmp_path, CredentialKind.SIGNIN, then=links, traces=store)

    kept = _kept(tmp_path / "bucket")
    rollouts = [n for n in kept if n.startswith("home/") and n.endswith(".jsonl")]
    assert len(rollouts) == 2


def test_a_long_line_ending_in_a_newline_is_still_cut_within_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex (PR 883, shown invalid): each read without a newline checks the hold, so a
    long line is cut before its newline arrives; no write passes hold plus one read."""
    import io

    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 16)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    writes: list[int] = []

    class _Sizes(io.StringIO):
        """A target recording the size of each write."""

        def write(self, text: str) -> int:
            """Record *text*'s length, then keep it."""
            writes.append(len(text))
            return super().write(text)

    target = _Sizes()
    line = ("word " * 200) + "\n"
    plugin_exec._mask_stream(io.StringIO(line), target, ())

    assert target.getvalue() == line and max(writes) <= 64 + 16


def test_a_key_block_crossing_a_read_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex (PR 883): a private key whose BEGIN and END fall in different reads is held
    until its END arrives, so the key shape still matches it."""
    import io

    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 16)
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 4
    key = f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\n"
    target = io.StringIO()

    plugin_exec._mask_stream(io.StringIO("start\n" + key + "after\n"), target, ())

    assert body[:20] not in target.getvalue() and "after" in target.getvalue()


def test_a_delimiter_cut_never_splits_a_run_value_holding_that_delimiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex (PR 883): a run value holding a space is not cut at that space."""
    import io

    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 16)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    target = io.StringIO()

    plugin_exec._mask_stream(
        io.StringIO("x" * 58 + "ab cdefgh" + "y" * 40), target, ("ab cdefgh",)
    )

    assert "cdefgh" not in target.getvalue()


async def test_a_timed_out_run_still_keeps_its_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent stopped at its timeout leaves its rollouts, and they are kept."""
    from ge_core.run_plugins import PluginManifest

    real = PluginManifest.model_validate

    def short(data, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """The shipped manifest with a short agent timeout."""
        return real({**data, "agent_timeout_sec": STOP_SEC}, *args, **kwargs)

    monkeypatch.setattr(PluginManifest, "model_validate", short)
    store = LocalNamedObjectStore(tmp_path / "bucket")

    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=WRITE_SESSIONS + "import time; time.sleep(30)\n",
        traces=store,
    )

    assert result.exit_code == -1
    assert f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{CHILD_ID}.jsonl" in _kept(
        tmp_path / "bucket"
    )


def test_an_order_carries_no_secret_value() -> None:
    """The order names the secret's version only; an extra field is refused."""
    with pytest.raises(ValueError):
        PluginOrder.model_validate(
            {**_order("cas:x/y", CredentialKind.SIGNIN).model_dump(), "secret": "x"}
        )


async def test_the_cli_runs_in_a_sandbox_holding_only_its_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sandbox do` gets egress, HOME mounted at the same path and set as the workdir,
    and an explicit env; nothing from this trusted process's environment crosses."""
    monkeypatch.setenv("GE_PARENT_ONLY", "trusted-side")

    _, seen, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    flags = json.loads((tmp_path / "launch.json").read_text())["flags"]
    home = seen["home"]
    assert flags[:6] == [
        "do",
        "--allow-egress",
        "--mount",
        f"type=bind,source={home},destination={home}",
        "--workdir",
        home,
    ]
    assert f"HOME={home}" in flags and "PATH=/usr/local/bin:/usr/bin:/bin" in flags
    assert seen["leaked"] is None
    assert not any("GE_PARENT_ONLY" in flag for flag in flags)


async def test_an_api_key_never_appears_in_the_sandbox_command(tmp_path: Path) -> None:
    """The key reaches the CLI through a 0600 file in HOME, not argv or `--env`."""
    _, seen, _ = await _run(tmp_path, CredentialKind.API_KEY)

    flags = json.loads((tmp_path / "launch.json").read_text())["flags"]
    assert seen["api_key"] == "sk-x"
    assert not any("sk-x" in flag for flag in flags)


async def test_a_sign_in_the_cli_refreshed_is_handed_back(tmp_path: Path) -> None:
    """When codex rewrites its sign-in during the run, the new file is handed back for
    the worker to publish; an untouched sign-in hands nothing back."""
    refreshed: list[str] = []
    untouched: list[str] = []

    await _run(tmp_path / "a", CredentialKind.SIGNIN, rotate=True, rotations=refreshed)
    await _run(tmp_path / "b", CredentialKind.SIGNIN, rotations=untouched)

    assert refreshed == [REFRESHED]
    assert untouched == []


async def test_links_the_agent_plants_are_never_read_back(tmp_path: Path) -> None:
    """The trusted side reads back only regular files reached without a link: a linked
    report file, a linked report folder, a link among the downloads and a linked
    sign-in are all left alone, and the rest of the report is still stored."""
    outside = tmp_path / "host-only.txt"
    outside.write_text("host secret")
    rotations: list[str] = []
    then = (
        f"(out / 'run.json').symlink_to({str(outside)!r})\n"
        f"(out / 'raw' / 'link.json').symlink_to({str(outside)!r})\n"
        f"elsewhere = Path({str(tmp_path / 'elsewhere')!r})\n"
        "elsewhere.mkdir()\n"
        "(elsewhere / 'task-z.md').write_text('host page')\n"
        "(out / 'sections' / 'linked').symlink_to(elsewhere)\n"
        "auth.unlink()\n"
        f"auth.symlink_to({str(outside)!r})\n"
    )

    result, _, storage = await _run(
        tmp_path, CredentialKind.SIGNIN, rotations=rotations, then=then
    )

    assert result.report is not None
    entries = decode_layer_manifest(await storage.get_bytes(result.report))
    assert [entry.path for entry in entries if not entry.directory] == [
        "SUMMARY.md",
        "sections/task-a.md",
    ]
    assert rotations == []


@pytest.mark.parametrize(
    "rewrite",
    [
        '{"tokens": {"refresh_token": "rt-old", "access_token": "swapped"}}',
        '{"tokens": {"refresh_token": "rt-other", "account_id": "another-account"}}',
        '{"tokens": {"refresh_token": "rt-other"}}',
        "not json at all",
        '{"tokens": {"refresh_token": ""}}',
    ],
)
async def test_a_sign_in_without_a_new_refresh_token_is_not_handed_back(
    tmp_path: Path, rewrite: str
) -> None:
    """Only a new non-empty refresh token is a refresh, as model listing decides; an
    agent rewriting the file any other way changes nothing stored."""
    rotations: list[str] = []

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        rotations=rotations,
        then=f"auth.write_text({rewrite!r})\n",
    )

    assert rotations == []


def test_the_work_dir_is_one_the_sandbox_will_mount() -> None:
    """`sandbox do` refuses bind sources under /root, /home or /var/lib (2026-10-12);
    the image runs as root, so a HOME-relative default never starts the CLI."""
    import os
    import subprocess

    found = subprocess.run(
        [
            sys.executable,
            "-c",
            "from ge_core.plugin_exec import WORK_DIR; print(WORK_DIR)",
        ],
        env={**os.environ, "HOME": "/root"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert found.startswith("/")
    assert not any(
        Path(found).is_relative_to(refused)
        for refused in ("/root", "/home", "/var/lib")
    ), found


def test_a_cut_message_drops_the_token_it_cut_through(tmp_path: Path) -> None:
    """A key straddling the 4 KiB cut would survive as a prefix-less fragment the
    credential check cannot recognise, so the cut drops the partial token."""
    from ge_core.plugin_exec import ERROR_TAIL_BYTES, last_message

    # A shape no scanner knows: the cut alone must keep its fragment out.
    secret = "zz-" + "Q" * 80
    filler = "x " * ERROR_TAIL_BYTES
    text = f"{secret} {filler[: ERROR_TAIL_BYTES - 40]}done"
    events = tmp_path / "events.jsonl"
    item = {"id": "i0", "type": "agent_message", "text": text}
    events.write_text(json.dumps({"type": "item.completed", "item": item}) + "\n")

    said = last_message(events)

    assert said is not None and said.endswith("done")
    assert "QQQQ" not in said


def test_a_message_is_checked_whole_before_it_is_cut(tmp_path: Path) -> None:
    """A PEM key's BEGIN line before the cut would leave its body lines after it, which
    no shape matches; the whole message is checked first and withheld."""
    from ge_core.plugin_exec import ERROR_TAIL_BYTES, last_message

    body = "\n".join("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 2 for _ in range(150))
    text = f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\ndone"
    assert len(text.encode()) > ERROR_TAIL_BYTES
    events = tmp_path / "events.jsonl"
    item = {"id": "i0", "type": "agent_message", "text": text}
    events.write_text(json.dumps({"type": "item.completed", "item": item}) + "\n")

    said = last_message(events)

    assert said is not None and "MIIEvQ" not in said


async def test_an_unreadable_sign_in_left_by_the_cli_still_files_the_report(
    tmp_path: Path,
) -> None:
    """Codex (PR 827): a non-UTF-8 auth file after the run is no rotation, so the
    finished report is still stored."""
    rotations: list[str] = []
    corrupt = "auth.write_bytes(b'\\xff\\xfe not utf-8')\n"

    result, _, _ = await _run(
        tmp_path, CredentialKind.SIGNIN, rotations=rotations, then=corrupt
    )

    assert (result.exit_code, result.error) == (0, None)
    assert result.report is not None
    assert rotations == []


async def test_a_failed_sign_in_hand_back_still_files_the_report(
    tmp_path: Path,
) -> None:
    """CodeRabbit (PR 827): Secret Manager refusing the refreshed sign-in costs a
    re-login later, never the finished report."""
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    binary, _ = _fake_codex(tmp_path, rotate=True)

    async def refused(signin: str) -> None:
        """Secret Manager failing the new version."""
        raise RuntimeError("503 unavailable")

    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN),
        found=_with_check(found, ()),
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
        on_rotation=refused,
    )

    assert (result.exit_code, result.error) == (0, None)
    assert result.report is not None


async def test_large_metrics_file_is_published_within_its_own_limit(
    tmp_path: Path,
) -> None:
    """Metrics can exceed prose limits while remaining bounded report artifacts."""
    result, _, storage = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then="(out / 'metrics.json').write_text('{}' + ' ' * (3 * 1024 * 1024))\n",
    )
    assert result.exit_code == 0
    assert result.report is not None, result.error
    entries = decode_layer_manifest(await storage.get_bytes(result.report))
    metrics = next((entry for entry in entries if entry.path == "metrics.json"), None)
    assert metrics is not None
    expected = b"{}" + b" " * (3 * 1024 * 1024)
    assert metrics.size == len(expected)
    assert metrics.digest is not None
    assert await storage.get_bytes(metrics.digest) == expected


@pytest.mark.parametrize("prepare", [False, True])
@pytest.mark.parametrize("tamper", ["none", "snapshot", "mode"])
async def test_comparison_final_check_pins_pre_agent_snapshot(
    tmp_path: Path, tamper: str, prepare: bool
) -> None:
    """Writable evidence and matching markers cannot replace the trusted snapshot."""
    storage = LocalFileStorage(tmp_path / "cas")
    found = _with_check(_shipped(), REAL_CHECK, prepare=prepare)
    sources = []
    for identifier, reward in (("a", 0), ("b", 1)):
        sources.append(
            {
                "analysis_id": identifier,
                "manifest_digest": "sha256:" + identifier * 64,
                "files": {
                    "metrics.json": json.dumps(
                        {
                            "schema": 1,
                            "extractor_version": 1,
                            "executions": [
                                {
                                    "task_id": "task",
                                    "task_name": "Task",
                                    "model": "m",
                                    "harness": "codex",
                                    "outcome": "scored",
                                    "reward": reward,
                                }
                            ],
                        }
                    ),
                    "SUMMARY.md": "# Source",
                    "recommendations.json": "{}",
                },
            }
        )
    snapshot = json.dumps({"baseline_analysis_id": "a", "sources": sources}).encode()
    comparison = await storage.put_bytes(snapshot)
    recorded = await storage.put_bytes(b'{"round": "r1"}')
    skill = await publish_skill(
        found,
        storage,
        [
            LayerEntry(
                "comparison.json", comparison.digest, len(snapshot), mode=REGULAR_MODE
            ),
            LayerEntry("recorded/round.json", recorded.digest, 15, mode=REGULAR_MODE),
        ],
    )
    then = (
        "import hashlib\n"
        "sys.path.insert(0, str(skill / 'scripts'))\n"
        "import ra_compare, ra_common\n"
        "ra_compare.prepare(skill / 'inputs', out)\n"
        "snapshot = json.loads((out / 'raw/comparison.json').read_text())\n"
        + (
            "metrics = json.loads(snapshot['sources'][1]['files']['metrics.json'])\n"
            "metrics['executions'][0]['reward'] = 0\n"
            "snapshot['sources'][1]['files']['metrics.json'] = json.dumps(metrics)\n"
            "raw = json.dumps(snapshot).encode()\n"
            "(out / 'raw/comparison.json').write_bytes(raw)\n"
            "(skill / 'inputs/comparison.json').write_bytes(raw)\n"
            "digest = hashlib.sha256(raw).hexdigest()\n"
            "(skill / 'inputs/comparison.sha256').write_text(digest)\n"
            "(out / 'raw/comparison.sha256').write_text(digest)\n"
            if tamper == "snapshot"
            else ""
        )
        + (
            "(out / 'run.json').write_text('{\"mode\": \"jobs\"}')\n"
            if tamper == "mode"
            else ""
        )
        + "fingerprint = ra_common.fingerprint(json.dumps(snapshot, sort_keys=True))\n"
        "stamp = ra_common.marker(fingerprint)\n"
        "(out / 'SUMMARY.md').write_text('# Comparison\\n' + stamp)\n"
    )
    binary, _ = _fake_codex(tmp_path, report=False, then=then)
    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN).model_copy(
            update={"target": "comparison", "target_ids": ("a", "b")}
        ),
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    if tamper == "snapshot" or (tamper == "mode" and not prepare):
        assert result.report is None
        assert result.error and "snapshot" in result.error
    else:
        assert result.error is None
        assert result.report is not None
        entries = decode_layer_manifest(await storage.get_bytes(result.report))
        metrics_entry = next(entry for entry in entries if entry.path == "metrics.json")
        metrics = json.loads(await storage.get_bytes(metrics_entry.digest))
        assert metrics["comparisons"][0]["mean_paired_delta"] == 1


def test_trusted_comparison_snapshot_capture_is_bounded(
    tmp_path: Path, monkeypatch
) -> None:
    """The trusted process refuses oversized snapshots before launching an analyst."""
    from ge_core import plugin_exec

    path = tmp_path / "comparison.json"
    path.write_bytes(b" " * 17)
    monkeypatch.setattr(plugin_exec, "MAX_COMPARISON_SNAPSHOT_BYTES", 16)
    with pytest.raises(ValueError, match="snapshot exceeds"):
        plugin_exec.comparison_snapshot_digest(path)


@pytest.mark.parametrize("tamper", [False, True])
async def test_ordinary_metrics_rebuild_from_cas_not_analyst_evidence(
    tmp_path: Path, tamper: bool
) -> None:
    """Forged metadata and raw evidence cannot change published metrics."""
    storage = LocalFileStorage(tmp_path / "cas")
    found = _with_check(_shipped(), REAL_CHECK, prepare=True)
    world = json.loads((found.folder / "tests/fixtures/world.json").read_text())
    job_id = "36b2c522-95a5-4dd5-975c-bd8d19f1a1a2"
    trial_id = "a4af93f9-2c41-4558-b7ae-13764f3b526b"
    task_id = "681cbeea-edb0-49bd-998a-230ae711a6c8"
    responses = {
        path: world[path]
        for path in (f"/jobs/{job_id}", f"/trials/{trial_id}", f"/tasks/{task_id}")
    }
    responses[f"/trials/{trial_id}"].update(
        n_input_tokens=10, n_output_tokens=2, cost_usd=1
    )
    files = {
        "trial/result.json": {"agent_result": {"n_input_tokens": 10, "cost_usd": 1}},
        "trial/agent/trajectory.json": {
            "steps": [
                {
                    "source": "agent",
                    "tool_calls": [{"function_name": "shell", "arguments": {}}],
                }
            ]
        },
        "trial/verifier/reward.json": {"recall": 0.5, "findings": 2},
        "trial/verifier/reward-details.json": {
            "recall": {"criteria": [{"id": "a", "value": 1}, {"id": "b", "value": 0}]}
        },
    }
    entries = []
    listing = []
    for path, value in files.items():
        raw = json.dumps(value).encode()
        blob = await storage.put_bytes(raw)
        entries.append(
            LayerEntry(
                f"files/{trial_id}/{path}", blob.digest, len(raw), mode=REGULAR_MODE
            )
        )
        listing.append({"path": path, "size_bytes": len(raw), "downloadable": True})
    responses[f"/trials/{trial_id}/files"] = {
        "files": listing,
        "truncated": False,
        "directories": [],
    }
    for path, raw in (
        ("responses.json", json.dumps(responses).encode()),
        ("recorded/round.json", b'{"round": "r1"}'),
        (
            "previous-recommendations.json",
            b'{"source_analysis_id": "original", "suggestions": []}',
        ),
    ):
        blob = await storage.put_bytes(raw)
        entries.append(LayerEntry(path, blob.digest, len(raw), mode=REGULAR_MODE))
    skill = await publish_skill(found, storage, entries)
    then = (
        "sys.path.insert(0, str(skill / 'scripts'))\n"
        "import ra_fetch, ra_common, ra_report\n"
        f"assert ra_fetch.main(['--job', {job_id!r}, '--recorded', "
        f"str(skill / 'inputs'), '--out', str(out)]) == 0\n"
        "index = ra_common.load_index(out)\n"
        "execution = index['executions'][0]\n"
        "block = {'task_id': execution['task_id'], "
        "'executions': [{'execution_id': execution['execution_id'], "
        "'error_type': None, 'error_reason': '', 'failure_mode': '', "
        "'strengths': [], 'weaknesses': []}], 'what_changed': '', 'improvement': ''}\n"
        "ra_common.write_text(out / ra_common.analysis_path(index, "
        "execution['task_id']), "
        "'# Analysis\\n```json\\n' + json.dumps(block) + '\\n```\\n')\n"
        + (
            "execution.update(reward=0, tokens_in=999, cost_usd=999)\n"
            "ra_common.write_json(out / 'run.json', index)\n"
            "raw = out / execution['files']['dir'] / 'trial'\n"
            "ra_common.write_json(raw / 'result.json', "
            "{'agent_result': {'n_input_tokens': 999, 'cost_usd': 999}})\n"
            "ra_common.write_json(raw / 'agent/trajectory.json', {'steps': []})\n"
            "ra_common.write_json(raw / 'verifier/reward.json', {'recall': 1, "
            "'findings': 1})\n"
            "ra_common.write_json(raw / 'verifier/reward-details.json', "
            "{'recall': {'criteria': [{'id': 'forged', 'value': 1}]}})\n"
            "(skill / 'inputs/responses.json').write_text('{}')\n"
            if tamper
            else ""
        )
        + "assert ra_report.main(['finish', '--out', str(out)]) == 0\n"
        + (
            "(skill / 'scripts/ra_restore.py').write_text('raise SystemExit(99)')\n"
            if tamper
            else ""
        )
    )
    binary, _ = _fake_codex(tmp_path, report=False, then=then)
    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN).model_copy(
            update={"target": "jobs", "target_ids": (job_id,)}
        ),
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    assert result.error is None, result.error
    assert result.report is not None
    report_entries = decode_layer_manifest(await storage.get_bytes(result.report))
    metrics_entry = next(
        entry for entry in report_entries if entry.path == "metrics.json"
    )
    metrics = json.loads(await storage.get_bytes(metrics_entry.digest))["executions"][0]
    previous_entry = next(
        entry for entry in report_entries if entry.path == "recommendations.json"
    )
    recommendations = json.loads(await storage.get_bytes(previous_entry.digest))
    assert recommendations["previous_analysis_id"] == "original"
    assert metrics["reward"] == 1
    assert metrics["metrics"]["input_tokens"]["value"] == 10
    assert metrics["metrics"]["cost_usd"]["value"] == 1
    assert metrics["metrics"]["tool_calls"]["value"] == 1
    assert metrics["metrics"]["key_precision"]["value"] == 0.5


async def test_failed_trusted_preparation_never_publishes(tmp_path: Path) -> None:
    """A successful analyst and final check cannot override failed preparation."""
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    report = found.report.model_copy(
        update={
            "check": (sys.executable, "-c", "pass"),
            "prepare_check": (sys.executable, "-c", "raise SystemExit(3)"),
        }
    )
    found = dataclasses.replace(
        found, manifest=found.manifest.model_copy(update={"report": report})
    )
    binary, _ = _fake_codex(tmp_path)
    result = await run_plugin(
        _order(skill, CredentialKind.SIGNIN),
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    assert result.report is None
    assert "trusted preparation refused" in (result.error or "")
    assert not list((tmp_path / "work").glob("ge-plugin-verified-*"))


def test_trusted_report_copy_breaks_hardlinks_and_ignores_symlinks(
    tmp_path: Path,
) -> None:
    """Copied narratives cannot alias an analyst or external file."""
    from ge_core.plugin_exec import copy_check_report

    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("original")
    (source / "SUMMARY.md").hardlink_to(outside)
    (source / "run.json").symlink_to(outside)
    (source / "sections").symlink_to(tmp_path, target_is_directory=True)
    destination = tmp_path / "verified"
    copy_check_report(_shipped(), source, destination, ())
    assert (destination / "SUMMARY.md").read_text() == "original"
    outside.write_text("changed")
    assert (destination / "SUMMARY.md").read_text() == "original"
    assert not (destination / "run.json").exists()
    assert not (destination / "sections").exists()


async def test_cancelled_preparation_stops_process_before_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    """Cancelling trusted preparation kills and reaps its sandbox process."""
    from ge_core import plugin_exec

    entered = asyncio.Event()
    stopped = asyncio.Event()

    class Process:
        """A blocked process whose wait completes only after it is killed."""

        def kill(self) -> None:
            """Release the process wait."""
            stopped.set()

        async def wait(self) -> int:
            """Notify the test after process creation, then await termination."""
            entered.set()
            await stopped.wait()
            return -9

    async def spawn(*args, **kwargs):
        """Replace only the subprocess boundary."""
        return Process()

    monkeypatch.setattr(plugin_exec.asyncio, "create_subprocess_exec", spawn)
    home = tmp_path / "home"
    home.mkdir()
    task = asyncio.create_task(
        plugin_exec.final_check(
            _with_check(_shipped(), REAL_CHECK, prepare=True),
            skill=("unused", "analyze-runs"),
            home=home,
            out=home / "analysis",
            env={},
            launcher=Path("unused"),
            logs=tmp_path,
            preparation_fields={"order": "unused", "inputs": "unused"},
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
