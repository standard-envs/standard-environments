"""The plugin container's entrypoint against a fake codex: the skill installed in its
HOME, one CLI run, the report stored as a layer, usage parsed from its JSON events."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath
from typing import IO
from uuid import uuid4

import pytest

from ge_core import native_trace
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import skill_reference_parts
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.layer_manifest import (
    REGULAR_MODE,
    LayerEntry,
    decode_layer_manifest,
    encode_layer_manifest,
)
from ge_core.pinned_clis import PINNED_CLIS, pinned_cli, plugin_harnesses
from ge_core.plugin_exec import (
    FINISH_RESERVE_SEC,
    STAGE_RESERVE_SEC,
    WITHHELD,
    CredentialKind,
    PluginOrder,
    PluginResult,
    execution_timeout,
    gateway_env,
    graph_project,
    ordered_plugin,
    parse_usage,
    run_plugin,
    stage_inputs,
    stage_run_files,
    write_gateway_files,
)
from ge_core.run_plugins import (
    RUN_FILES_LIST,
    Plugin,
    plugin,
    plugins_root,
    publish_skill,
)

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the first trace conversion test that resolves a model name.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401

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

#: The timeout tests' configured agent limit.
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
        "    'input': (home / 'inputs/recorded/round.json').read_text(),\n"
        "    'auth': auth.read_text() if auth.exists() else None,\n"
        "    'auth_mode': auth.exists() and stat.S_IMODE(auth.stat().st_mode),\n"
        "    'api_key': os.environ.get('OPENAI_API_KEY'),\n"
        "    'base_url': os.environ.get('OPENAI_BASE_URL'),\n"
        "    'config': (home / '.codex/config.toml').read_text()\n"
        "        if (home / '.codex/config.toml').exists() else None,\n"
        "    'leaked': os.environ.get('GE_PARENT_ONLY'),\n"
        "    'path': os.environ.get('PATH'),\n"
        "    'corepack_home': os.environ.get('COREPACK_HOME'),\n"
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
REAL_CHECK += ("--out", "{out}", "--partial")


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


def test_main_uses_pinned_claude_when_base_binary_is_absent(tmp_path, monkeypatch):
    """The image entrypoint passes its installed Claude fallback to the run path."""
    from ge_core import pinned_clis, plugin_exec, plugin_session
    from ge_core.adapters import gcs_storage
    from ge_core.gcp_batch import client, objects

    pinned = tmp_path / "claude-code"
    pinned.write_text("installed CLI")
    monkeypatch.setattr(pinned_clis, "CONVERSATION_CLI_DIR", tmp_path)
    monkeypatch.setattr(pinned_clis.shutil, "which", lambda _: None)
    monkeypatch.delenv(plugin_session.SESSION_ORDER_ENV, raising=False)
    order = _order("cas:fixture/run-analysis", CredentialKind.API_KEY).model_copy(
        update={"cli": "claude-code", "model": "claude-fixture", "effort": None}
    )
    monkeypatch.setenv(plugin_exec.ORDER_ENV, order.model_dump_json())
    monkeypatch.setattr(gcs_storage, "GcsStorage", lambda *args, **kwargs: None)
    monkeypatch.setattr(objects, "GcsNamedObjectStore", lambda *args, **kwargs: None)
    monkeypatch.setattr(client, "read_secret_version", lambda _: "fixture-secret")
    launches = []

    async def run(selected_order, **kwargs):
        """Capture the real entrypoint's launch boundary without cloud/provider I/O."""
        launches.append((selected_order.cli, kwargs["binary"]))
        return PluginResult(exit_code=0)

    monkeypatch.setattr(plugin_exec, "run_plugin", run)
    assert plugin_exec.main(["--work", str(tmp_path)]) == 0
    assert launches == [("claude-code", pinned)]


#: `_run`'s default address: the gateway's for an API-key order, none for a sign-in.
_GATEWAY_BY_KIND: object = object()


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
    gateway_base_url: str | None | object = _GATEWAY_BY_KIND,
) -> tuple[PluginResult, dict, LocalFileStorage]:
    """One run against the fake codex: its result, what it saw, and the store. An
    API-key order names the gateway, the only way a key reaches a CLI."""
    if gateway_base_url is _GATEWAY_BY_KIND:
        gateway_base_url = (
            "https://gateway.example" if credential is CredentialKind.API_KEY else None
        )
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
        _order(skill, credential).model_copy(
            update={"gateway_base_url": gateway_base_url}
        ),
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


async def test_the_skill_lands_where_the_row_says_and_its_inputs_in_home(
    tmp_path: Path,
) -> None:
    """SKILL.md and scripts sit in codex's skills dir, the staged inputs in HOME/inputs,
    and codex runs once from HOME with the rendered prompt after `--`."""
    _, seen, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    assert {"SKILL.md", "scripts"} <= set(seen["skill"])
    assert "inputs" not in seen["skill"]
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
    assert f"--recorded {seen['home']}/inputs --out" in argv[-1]


def _listing_cli(tmp_path: Path) -> tuple[Path, Path]:
    """A CLI that records its argv, its HOME and every file under it in `seen.json`."""
    seen = tmp_path / "seen.json"
    binary = tmp_path / "bin" / "cli"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "home = Path(os.environ['HOME'])\n"
        "files = [p for p in home.rglob('*') if p.is_file()]\n"
        "argv = sys.argv[1:]\n"
        "flag = '--instruction-file'\n"
        "named = argv.index(flag) + 1 if flag in argv else 0\n"
        f"Path({str(seen)!r}).write_text(json.dumps({{\n"
        "    'argv': argv, 'home': str(home),\n"
        "    'prompt_file': Path(argv[named]).read_text() if named else '',\n"
        "    'files': sorted(p.relative_to(home).as_posix() for p in files),\n"
        "}))\n"
    )
    binary.chmod(0o755)
    return binary, seen


@pytest.mark.parametrize("harness", plugin_harnesses())
async def test_staged_inputs_sit_outside_every_clis_skill_folder(
    tmp_path: Path, harness: str
) -> None:
    """Staged run files sit outside every CLI's skill folder, which codex scans and
    watches recursively (EMFILE on a 50-trial group); `{inputs}` names their folder."""
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    binary, seen_path = _listing_cli(tmp_path)
    row = pinned_cli(harness)
    assert row is not None and row.run is not None
    # A harness with no sign-in of its own (the langgraph runner) runs on an API key.
    signs_in = bool(row.signin_file or row.run.signin_env)
    await run_plugin(
        _order(
            skill, CredentialKind.SIGNIN if signs_in else CredentialKind.API_KEY
        ).model_copy(
            update={
                "cli": harness,
                "gateway_base_url": None if signs_in else "https://gateway.example",
            }
        ),
        found=_with_check(found, ()),
        storage=storage,
        secret=SIGNED_IN if signs_in else "sk-x",
        work=tmp_path / "work",
        binary=binary,
        launcher=_fake_sandbox(tmp_path),
    )
    seen = json.loads(seen_path.read_text())

    assert f"{row.run.skills_dir}/{found.skill.name}/SKILL.md" in seen["files"]
    roots = [cli.run.skills_dir for cli in PINNED_CLIS if cli.run is not None]
    staged = [PurePosixPath(p) for p in seen["files"] if p.endswith("round.json")]
    assert len(staged) == 1
    assert not any(staged[0].is_relative_to(root) for root in roots)
    folder = staged[0].parent.parent
    assert not any(part.startswith(".") for part in folder.parts)
    # The prompt names the staged folder, in argv or, for a runner, in its prompt file.
    assert f"{seen['home']}/{folder}/" in " ".join([*seen["argv"], seen["prompt_file"]])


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


async def test_a_gateway_run_reaches_the_cli_at_the_gateway_address(
    tmp_path: Path,
) -> None:
    """A gateway-routed run hands the CLI its gateway key and the gateway's address
    for the CLI's protocol; a sign-in run sets no address."""
    _, routed, _ = await _run(
        tmp_path / "routed",
        CredentialKind.API_KEY,
        gateway_base_url="https://gateway.example",
    )
    _, signed_in, _ = await _run(tmp_path / "signin", CredentialKind.SIGNIN)

    assert (routed["api_key"], routed["base_url"]) == (
        "sk-x",
        "https://gateway.example/v1",
    )
    assert signed_in["base_url"] is None


async def test_a_codex_gateway_run_reads_the_gateway_as_a_named_provider(
    tmp_path: Path,
) -> None:
    """A routed run's HOME holds a named provider at the gateway's address and no key,
    since the built-in one sends a compaction item gateways reject; a sign-in's none."""
    import tomllib

    _, routed, _ = await _run(tmp_path / "routed", CredentialKind.API_KEY)
    _, signed_in, _ = await _run(tmp_path / "signin", CredentialKind.SIGNIN)

    config = tomllib.loads(routed["config"])
    assert config["model_provider"] == "ge_gateway"
    assert config["model_providers"]["ge_gateway"] == {
        "name": "GE gateway",
        "base_url": "https://gateway.example/v1",
        "env_key": "OPENAI_API_KEY",
        "wire_api": "responses",
        "requires_openai_auth": False,
    }
    assert "sk-x" not in routed["config"]
    assert signed_in["config"] is None


def test_a_row_with_only_data_gets_its_gateway_files(tmp_path: Path) -> None:
    """A new CLI's files are a row's `gateway_files`: written under HOME at the
    channel's address with no code edit, and none without a gateway address."""
    run = dataclasses.replace(
        pinned_cli("codex").run,
        gateway_files={"conf/new-cli.toml": "url = {base_url}\n"},
    )

    write_gateway_files(tmp_path / "none", run, base_url=None)
    write_gateway_files(tmp_path, run, base_url="https://gateway.example")

    assert not (tmp_path / "none").exists()
    assert (tmp_path / "conf/new-cli.toml").read_text() == (
        "url = https://gateway.example/v1\n"
    )


async def test_an_api_key_order_with_no_gateway_address_is_refused(
    tmp_path: Path,
) -> None:
    """An API key reaches a CLI only as the run's gateway key, so an order carrying
    one with no gateway address is refused before the key is written anywhere."""
    with pytest.raises(ValueError, match="only through the gateway"):
        await _run(tmp_path, CredentialKind.API_KEY, gateway_base_url=None)

    assert not list((tmp_path / "work").glob("**/.plugin-api-key"))


async def test_a_gateway_route_never_carries_a_sign_in(tmp_path: Path) -> None:
    """A sign-in cannot be a gateway key, so an order pairing them is refused."""
    with pytest.raises(ValueError, match="gateway key"):
        await _run(
            tmp_path,
            CredentialKind.SIGNIN,
            gateway_base_url="https://gateway.example",
        )


def test_every_plugin_rows_gateway_channel_is_the_job_routes() -> None:
    """A plugin row's channel is the one the same harness's job route uses, where the
    job table offers a route; langgraph's stays blocked for task-supplied projects."""
    from ge_core.harbor.provider_support import (
        PINNED_HARNESS_PROVIDER_SUPPORT,
        gateway_channel_for,
    )
    from ge_core.plugin_exec import gateway_channel

    keyed = [
        row.run
        for row in PINNED_CLIS
        if row.run is not None
        and row.run.api_key_env is not None
        and row.run.harbor_agent is not None
        and PINNED_HARNESS_PROVIDER_SUPPORT[row.run.harbor_agent].gateway_blocker
        is None
    ]
    assert keyed
    for run in keyed:
        assert run.harbor_agent is not None
        channel, route = gateway_channel(run), gateway_channel_for(run.harbor_agent)
        if run.harbor_agent == "pi":
            # A job names Pi's API to Harbor's agent; here the row's config names it.
            assert route.agent_kwargs == {"model_api": "openai-completions"}
            assert '"api": "openai-completions"' in "".join(run.gateway_files.values())
            route = dataclasses.replace(route, agent_kwargs={})
        assert channel == route


def test_claude_codes_gateway_env_pins_every_model_to_the_runs() -> None:
    """Claude Code gets the gateway address and every model it may reach for set to
    the run's model, since the run's key serves only that one; never a key."""
    row = pinned_cli("claude-code")
    assert row is not None and row.run is not None

    env = gateway_env(row.run, base_url="https://gateway.example", model="claude-x")

    assert env["ANTHROPIC_BASE_URL"] == "https://gateway.example"
    assert {
        env[name]
        for name in (
            "ANTHROPIC_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "CLAUDE_CODE_SUBAGENT_MODEL",
        )
    } == {"claude-x"}
    assert "ANTHROPIC_API_KEY" not in env


async def test_codex_token_counts_are_parsed_into_usage(tmp_path: Path) -> None:
    """Usage is the turn's token counts; plain text and other events are skipped."""
    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    assert result.usage == {
        "input_tokens": 1200,
        "cached_input_tokens": 800,
        "output_tokens": 90,
    }


def _agy_result(tokens: int, **counts: int) -> dict:
    """One cumulative Antigravity snapshot without its optional conversation ID."""
    return {"event": "result", "result": {"usage": {"input_tokens": tokens, **counts}}}


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([_agy_result(100), _agy_result(20)], 120),
        (
            [
                {"event": "init", "conversation_id": "a"},
                _agy_result(100),
                _agy_result(80),
                {"event": "init", "conversation_id": "a"},
                _agy_result(120),
                {**_agy_result(20), "conversation_id": "b"},
                {"event": "init", "conversation_id": "a"},
                _agy_result(10),
            ],
            150,
        ),
        (
            [
                {"event": "init", "conversation_id": "a"},
                _agy_result(100),
                {"event": "init"},
                _agy_result(120),
                _agy_result(20),
            ],
            240,
        ),
    ],
    ids=["anonymous-drop", "named-replay-and-switch", "anonymous-init"],
)
def test_agy_cleared_sessions(
    tmp_path: Path, events: list[dict], expected: int
) -> None:
    """A named replay stays cumulative and a fresh anonymous init forgets the ID."""
    path = tmp_path / "stdout.jsonl"
    path.write_text("\n".join(map(json.dumps, events)))
    assert parse_usage(path) == {
        "input_tokens": expected,
        "cached_input_tokens": 0,
        "output_tokens": 0,
    }


def test_agy_cleared_sessions_keep_partial_native_counters(tmp_path: Path) -> None:
    """A result's ID carries into later partial updates until the next switch."""
    first = _agy_result(90, cache_read_tokens=10, output_tokens=5)
    first["result"]["conversation_id"] = "a"
    last = _agy_result(17, cache_read_tokens=3, output_tokens=2)
    last["result"]["conversation_id"] = "b"
    update = {"event": "result", "result": {"usage": {"output_tokens": 8}}}
    path = tmp_path / "stdout.jsonl"
    path.write_text("\n".join(map(json.dumps, [first, update, _agy_result(80), last])))
    stat = path.stat()
    assert parse_usage(path, identity=(stat.st_dev, stat.st_ino)) == {
        "input_tokens": 120,
        "cached_input_tokens": 13,
        "output_tokens": 10,
    }


def test_claude_cleared_sessions_count_cumulative_results_once(tmp_path: Path) -> None:
    """Named repeats count cache reads and writes once in the prompt total."""
    first = {"type": "result", "session_id": "a"}
    events = [
        {**first, "usage": {"input_tokens": 80, "cache_read_input_tokens": 10}},
        {**first, "usage": {"input_tokens": 85, "cache_creation_input_tokens": 5}},
        {**first, "usage": {"input_tokens": 80, "output_tokens": 0}},
        {**first, "usage": None},
        {"type": "result", "session_id": "b", "usage": {"input_tokens": 20}},
        {"type": "result", "usage": {"output_tokens": 4}},
        {"type": "result", "usage": {"output_tokens": 3}},
    ]
    path = tmp_path / "stdout.jsonl"
    path.write_text("\n".join(map(json.dumps, events)))
    assert parse_usage(path) == {
        "input_tokens": 120,
        "cached_input_tokens": 10,
        "cache_write_input_tokens": 5,
        "output_tokens": 7,
    }


@pytest.mark.parametrize("provider", ["agy", "claude"])
def test_cleared_sessions_bound_stdout_memory(tmp_path: Path, provider: str) -> None:
    """Long IDs and anonymous resets contribute counts without retaining history."""
    import tracemalloc

    path = tmp_path / "stdout.jsonl"
    with path.open("w") as stream:
        for index in range(100):
            sid = str(index).zfill(64 * 1024)
            for tokens in (80, 100):
                if provider == "agy":
                    event = _agy_result(tokens)
                    event["result"]["conversation_id"] = sid
                else:
                    event = {
                        "type": "result",
                        "session_id": sid,
                        "usage": {"input_tokens": tokens},
                    }
                print(json.dumps(event), file=stream)
        if provider == "agy":
            print(json.dumps({"event": "init"}), file=stream)
            for tokens in range(500, -1, -1):
                print(json.dumps(_agy_result(tokens)), file=stream)
    tracemalloc.start()
    try:
        usage = parse_usage(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024 * 1024
    assert usage is not None
    assert usage["input_tokens"] == (135_250 if provider == "agy" else 10_000)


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


async def test_a_report_past_the_bundle_entry_limit_is_refused_before_any_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review (PR 1139): collection stops at every bundle's entry limit, so a
    report a reader could not open is never hashed or uploaded."""
    import ge_core.plugin_exec as plugin_exec

    monkeypatch.setattr(plugin_exec, "MAX_BUNDLE_ENTRIES", 1)

    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    assert (result.exit_code, result.report) == (0, None)
    assert result.error == "the report holds more than 1 entries"


async def test_a_report_past_64_mib_is_collected(tmp_path: Path) -> None:
    """Owner, 2026-10-21 (PR 1139): a report's total is capped at 10 TiB, not 64 MiB;
    files are hashed and uploaded one at a time, so nothing is held whole."""
    big = (
        "for n in range(40):\n"
        "    with open(out / 'sections' / f'big-{n}.md', 'wb') as f:\n"
        "        f.truncate(2 * 1024 * 1024)\n"
    )

    result, _, storage = await _run(tmp_path, CredentialKind.SIGNIN, then=big)

    assert (result.exit_code, result.error) == (0, None)
    assert result.report is not None
    entries = decode_layer_manifest(await storage.get_bytes(result.report))
    assert (
        sum(e.size or 0 for e in entries if e.path.startswith("sections/big-"))
        == 80 * 1024 * 1024
    )


async def test_a_report_past_five_thousand_files_is_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One analysis file per attempt can pass 5,000 files (PR 1139, 2026-10-21)."""
    import hashlib

    from ge_core import plugin_exec

    names = {f"sections/a-{n}.md" for n in range(5_001)}
    backing = tmp_path / "one-byte"
    backing.write_bytes(b"x")
    digest = "sha256:" + hashlib.sha256(b"x").hexdigest()
    rglob, open_file = Path.rglob, plugin_exec.open_plain_file
    put_file = LocalFileStorage.put_file
    uploaded = set()
    stored = None

    def walk(directory, pattern, *args, **kwargs):
        """Extend only the report directory's real traversal with synthetic files."""
        yield from rglob(directory, pattern, *args, **kwargs)
        if directory.name == "analysis" and pattern == "*":
            yield from (directory / name for name in names)

    def open_report(directory, path, *args, **kwargs):
        """Read the actual one-byte fixture for each synthetic path."""
        if directory.name == "analysis":
            dir_parts = directory.parts
            path_parts = path.parts
            if path_parts[: len(dir_parts)] != dir_parts:
                raise ValueError(f"{path!r} is not in the subpath of {directory!r}")
            if "/".join(path_parts[len(dir_parts) :]) in names:
                return open_file(backing.parent, backing, *args, **kwargs)
        return open_file(directory, path, *args, **kwargs)

    async def upload(storage, source, *, expected_digest, content_type=None):
        """Check content identity and store the repeated content once."""
        nonlocal stored
        parent = source.parent
        if parent.parent.name == "analysis":
            relative = f"{parent.name}/{source.name}"
            if relative in names:
                assert expected_digest == digest
                uploaded.add(relative)
                if stored is None:
                    stored = await storage.put_bytes(
                        backing.read_bytes(), content_type=content_type
                    )
                assert stored.digest == expected_digest and stored.size_bytes == 1
                return stored
        return await put_file(
            storage, source, expected_digest=expected_digest, content_type=content_type
        )

    monkeypatch.setattr(Path, "rglob", walk)
    monkeypatch.setattr(plugin_exec, "open_plain_file", open_report)
    monkeypatch.setattr(LocalFileStorage, "put_file", upload)
    result, _, storage = await _run(tmp_path, CredentialKind.SIGNIN)

    assert (result.exit_code, result.error) == (0, None)
    assert result.report is not None
    entries = decode_layer_manifest(await storage.get_bytes(result.report))
    assert sum(e.path.startswith("sections/a-") for e in entries) == 5_001
    assert {e.path for e in entries if e.path.startswith("sections/a-")} == names
    assert uploaded == names
    assert await storage.get_bytes(digest) == b"x"


async def test_a_report_whose_manifest_passes_the_reader_cap_uploads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 1139): filing refuses a manifest past what a reader opens, so
    collection checks the encoded manifest before uploading any file."""
    import ge_core.plugin_exec as plugin_exec

    uploaded: list[Path] = []
    put_file = LocalFileStorage.put_file

    async def recording(self, path: Path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Note each upload, then store it as the adapter does."""
        uploaded.append(Path(path))
        return await put_file(self, path, **kwargs)

    monkeypatch.setattr(LocalFileStorage, "put_file", recording)
    monkeypatch.setattr(plugin_exec, "MAX_REPORT_MANIFEST_BYTES", 10)

    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN)

    assert (result.exit_code, result.report) == (0, None)
    assert result.error == "the report's manifest is past the 16 MiB a reader opens"
    assert [path for path in uploaded if (tmp_path / "work") in path.parents] == []


async def test_a_reports_folders_count_toward_the_bundle_entry_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex (PR 1139): a report's folders become manifest entries too, so files alone
    could pass collection and leave a tree the reader refuses."""
    import ge_core.plugin_exec as plugin_exec

    nested = (
        "(out / 'sections' / 'deep').mkdir()\n"
        "(out / 'sections' / 'deep' / 'a.md').write_text('x')\n"
    )
    first, _, storage = await _run(
        tmp_path / "first", CredentialKind.SIGNIN, then=nested
    )
    assert first.report is not None
    entries = decode_layer_manifest(await storage.get_bytes(first.report))
    files = sum(not e.directory for e in entries)
    assert files < len(entries)
    monkeypatch.setattr(plugin_exec, "MAX_BUNDLE_ENTRIES", files)

    result, _, _ = await _run(tmp_path / "second", CredentialKind.SIGNIN, then=nested)

    assert (result.exit_code, result.report) == (0, None)
    assert result.error == f"the report holds more than {files} entries"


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
        "--partial",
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


@pytest.fixture
def expired_child(tmp_path, monkeypatch):
    """Model a started CLI whose one-shot wait expires, without spawning it."""
    from types import SimpleNamespace

    from ge_core import plugin_exec
    from ge_core.live import plugin_role
    from ge_core.run_plugins import PluginManifest

    real = PluginManifest.model_validate

    def short(data, *args, **kwargs):
        """Use the configured short timeout only for runnable plugins."""
        timed = (
            data if data.get("external") else {**data, "agent_timeout_sec": STOP_SEC}
        )
        return real(timed, *args, **kwargs)

    monkeypatch.setattr(PluginManifest, "model_validate", short)
    calls = []
    fixture = SimpleNamespace(calls=calls, rotate=False)

    class Child:
        """A running child whose exit is observable only after it is killed."""

        def __init__(self):
            """The started child has not yet exited."""
            self.returncode = None
            self.exited = asyncio.Event()

        def kill(self):
            """Record the stop and make the process exit."""
            assert self.returncode is None
            calls.append("kill")
            self.returncode = -9
            self.exited.set()

        async def wait(self):
            """Return the exit code once killed, otherwise remain pending."""
            await self.exited.wait()
            calls.append("wait")
            return self.returncode

    child = Child()

    async def spawn(*launch, stdout, stderr):
        """Write the same benign fixture outputs from the supplied launch HOME."""
        assert launch[0] == str(tmp_path / "bin/sandbox")
        split = launch.index("--")
        assert launch[split + 1] == str(tmp_path / "bin/codex")
        home = Path(launch[launch.index("--workdir") + 1])
        assert home.is_dir()
        assert stdout is not None and stderr is not None
        auth = home / ".codex/auth.json"
        assert auth.read_text() == SIGNED_IN
        if fixture.rotate:
            auth.write_text(REFRESHED)
        out = home / "analysis"
        out.mkdir(exist_ok=True)
        (out / "SUMMARY.md").write_text("# Summary\n")
        sessions = home / SESSIONS
        sessions.mkdir(parents=True)
        for sid, source in (
            (MAIN_ID, "exec"),
            (
                CHILD_ID,
                {
                    "subagent": {
                        "thread_spawn": {"parent_thread_id": MAIN_ID, "depth": 1}
                    }
                },
            ),
        ):
            meta = {"type": "session_meta", "payload": {"id": sid, "source": source}}
            (sessions / f"rollout-2026-10-12T16-09-30-{sid}.jsonl").write_text(
                json.dumps(meta) + "\n"
            )
        (tmp_path / "seen.json").write_text(json.dumps({"home": str(home)}))
        calls.append("spawn")
        return child

    async def expire(process, timeout):
        """Expire the deadline of the still-running child."""
        assert process is child and process.returncode is None
        assert timeout == STOP_SEC
        calls.append(("deadline", timeout))
        raise TimeoutError

    monkeypatch.setattr(
        plugin_role,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "create_subprocess_exec": spawn}),
    )
    monkeypatch.setattr(plugin_role, "_wait_for_exit", expire)
    monkeypatch.setattr(plugin_exec, "_conversion", lambda *args, **kwargs: None)
    return fixture


async def test_an_agent_past_its_timeout_is_stopped_and_files_no_report(
    tmp_path: Path, expired_child
) -> None:
    """The agent stops at its own timeout, leaving the reserve for check/upload."""
    rotations: list[str] = []
    expired_child.rotate = True

    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN, rotations=rotations)

    assert (result.exit_code, result.report) == (-1, None)
    assert result.error == f"the agent did not finish in {STOP_SEC}s"
    assert rotations == [REFRESHED]
    assert expired_child.calls == ["spawn", ("deadline", STOP_SEC), "kill", "wait"]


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
        f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{MAIN_ID}.jsonl.atif-status.json",
        f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{CHILD_ID}.jsonl",
        f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{CHILD_ID}.jsonl.atif-status.json",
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
    masked = [
        n
        for n in kept
        if "rollout-[redacted].jsonl" in n and not n.endswith(".atif-status.json")
    ]
    assert all(n + ".atif-status.json" in kept for n in masked)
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
    assert order.count("trace") == 6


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

    assert store.streamed == len(_kept(tmp_path / "bucket")) == 6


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

    monkeypatch.setattr(native_trace, "MAX_EVENT_LINE", 64)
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
    monkeypatch.setattr(native_trace, "MAX_EVENT_LINE", 8)
    events = tmp_path / "events.jsonl"
    events.write_text("a\n" + "x" * 20 + "\n" + "12345678")

    assert list(native_trace.event_lines(events)) == ["a\n", "12345678"]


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


@pytest.mark.parametrize(
    "credential",
    [
        "Authorization: Bearer   " + "Zq9Xv2Lm8Rt5Wp1Ks7Yb.~+/" * 2,
        '{"api_key": "correcthorse.battery staple 9f8e7d", "other": 1}',
    ],
)
def test_a_cut_at_the_hold_never_splits_a_bearer_or_keyed_value(
    monkeypatch: pytest.MonkeyPatch, credential: str
) -> None:
    """Handoff D (PR 1899): a line past the hold is not cut at a space or quote inside
    a bearer value or keyed value, so the copy equals one mask of the whole line."""
    import io

    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    for pad in range(70):
        line = "x" * pad + " " + credential + " y" * 40
        target = io.StringIO()
        plugin_exec._mask_stream(io.StringIO(line), target, ())
        assert target.getvalue() == plugin_exec._masked(line, ()) != line, pad


def test_a_trace_cut_moved_by_a_run_value_still_keeps_a_jwt_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify (handoff D): a run value at the held text's start sends the cut back to
    the whole text, which ends inside a JWT; the JWT must still be masked whole."""
    import io

    from ge_core import plugin_exec

    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUTfrRmOdA"
    )
    value = "Xr7Kp2Qm9Lw4Vb8Nz3Td"
    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1)
    # Only holds where two cover the JWT and its quotes; a longer match is cut (2519).
    for hold in range(len(jwt) // 2 + 2, 120):
        monkeypatch.setattr(plugin_exec, "TRACE_HOLD", hold)
        for start in ('["', '["x", "'):
            line = start + value + '", "' + jwt + '"]'
            target = io.StringIO()
            plugin_exec._mask_stream(io.StringIO(line), target, [value])
            assert target.getvalue() == plugin_exec._masked(line, [value]), hold


@pytest.mark.parametrize(
    "line",
    [json.dumps(["ab", "", "cd e"] * 400), '"' * 4000, '\\"' * 2000, "Bearer " * 600],
    ids=["json", "quotes", "escaped", "bearer"],
)
def test_a_trace_cut_is_not_walked_back_through_a_line_of_quotes(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """Verify (handoff D): a line past the hold made of open-looking quotes or `Bearer`
    is still copied in pieces of about the hold, never held whole."""
    import io

    from ge_core import plugin_exec

    pieces: list[str] = []
    real = plugin_exec._masked

    def counted(text: str, material: object) -> str:
        """The real mask, noting each piece it is given."""
        pieces.append(text)
        return real(text, material)  # type: ignore[arg-type]

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 50)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 600)
    monkeypatch.setattr(plugin_exec, "_masked", counted)
    target = io.StringIO()
    plugin_exec._mask_stream(io.StringIO(line), target, ())
    assert "".join(pieces) == line and max(map(len, pieces)) <= 1200


def test_a_held_trace_line_is_read_again_only_after_another_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key block left open holds the carry until the release at two holds (PR 2519),
    read once per further `TRACE_HOLD` plus the release's pass, never once per read."""
    import io

    from ge_core import plugin_exec

    calls: list[str] = []
    real = plugin_exec.before_open_match

    def counted(text: str, cut: int, longest: int | None = None) -> int:
        """The real hold-back, noting the text of each call."""
        calls.append(text)
        return real(text, cut, longest)

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    monkeypatch.setattr(plugin_exec, "before_open_match", counted)
    line = "x -----BEGIN RSA PRIVATE KEY----- " + "word " * 120
    target = io.StringIO()
    plugin_exec._mask_stream(io.StringIO(line), target, ())

    assert target.getvalue() == plugin_exec._masked(line, ())
    held = [text for text in calls if text.startswith("-----BEGIN")]
    assert len(held) <= 3 and len(calls) - len(held) <= len(line) // 64


def test_a_held_trace_of_short_lines_is_read_again_only_after_another_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 2519 (pre-push review): a newline that cannot end an open key block starts no
    further read of the whole carry, so a hold over short lines stays linear."""
    import io

    from ge_core import plugin_exec

    calls: list[str] = []
    real = plugin_exec.before_open_match

    def counted(text: str, cut: int, longest: int | None = None) -> int:
        """The real hold-back, noting the text of each call."""
        calls.append(text)
        return real(text, cut, longest)

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 10)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    monkeypatch.setattr(plugin_exec, "before_open_match", counted)
    line = "x -----BEGIN RSA PRIVATE KEY----- " + "word word\n" * 40
    target = io.StringIO()
    plugin_exec._mask_stream(io.StringIO(line), target, ())

    assert target.getvalue() == plugin_exec._masked(line, ())
    # Review (PR 2568, CI) shown invalid: the first forced cut writes `x `, so the held
    # carry starts at `-----BEGIN`; before the fix this counted 7 such scans and failed.
    assert len([text for text in calls if text.startswith("-----BEGIN")]) <= 3


@pytest.mark.parametrize(
    "line",
    ['"' + "A" * 1000, "x -----BEGIN RSA PRIVATE KEY----- " + "A" * 1000],
    ids=["quote", "key-block"],
)
def test_a_trace_match_open_past_a_full_hold_is_cut_like_any_line(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """2026-11-21 (PR 2519): a match still open a full `TRACE_HOLD` after its start is
    no credential, so the line is copied in pieces of at most two holds."""
    import io

    from ge_core import plugin_exec

    pieces: list[str] = []
    real = plugin_exec._masked

    def counted(text: str, material: object) -> str:
        """The real mask, noting each piece it is given."""
        pieces.append(text)
        return real(text, material)  # type: ignore[arg-type]

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    monkeypatch.setattr(plugin_exec, "_masked", counted)
    plugin_exec._mask_stream(io.StringIO(line), io.StringIO(), ())
    assert "".join(pieces) == line
    assert len(pieces) > 1 and max(map(len, pieces)) <= 128


@pytest.mark.parametrize("offset", range(96, 128))
def test_a_released_trace_hold_still_keeps_a_bearer_value_whole(
    monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    """PR 2519 (Greptile): the release cuts only a match open a full hold, so a
    `Bearer` value at the boundary inside a long open quote is still masked whole."""
    import io

    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    line = '"' + "a" * (offset - 2) + " Bearer Mn4Bv6Cx8Zl0Kj2Hg4Fd tail" + " t" * 40
    target = io.StringIO()
    plugin_exec._mask_stream(io.StringIO(line), target, ())
    written = target.getvalue()
    assert written == plugin_exec._masked(line, ()) and "Mn4Bv6" not in written


def test_a_held_trace_still_writes_each_line_its_newline_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-11-21 (PR 2519, Gitar): a hold that a newline closes writes that line at the
    newline, not once the carry has grown by another `TRACE_HOLD`."""
    import io

    from ge_core import plugin_exec

    pieces: list[str] = []
    real = plugin_exec._masked

    def counted(text: str, material: object) -> str:
        """The real mask, noting each piece it is given."""
        pieces.append(text)
        return real(text, material)  # type: ignore[arg-type]

    monkeypatch.setattr(plugin_exec, "TRACE_CHUNK", 1)
    monkeypatch.setattr(plugin_exec, "TRACE_HOLD", 64)
    monkeypatch.setattr(plugin_exec, "_masked", counted)
    line = '"' + "A" * 70 + "\n"
    plugin_exec._mask_stream(io.StringIO(line + "short line\n" * 20), io.StringIO(), ())
    assert pieces[0] == line


async def test_a_timed_out_run_still_keeps_its_traces(
    tmp_path: Path, expired_child
) -> None:
    """An agent stopped at its timeout leaves its rollouts, and they are kept."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN, traces=store)

    assert result.exit_code == -1
    assert f"home/{SESSIONS}/rollout-2026-10-12T16-09-30-{CHILD_ID}.jsonl" in _kept(
        tmp_path / "bucket"
    )
    assert expired_child.calls == ["spawn", ("deadline", STOP_SEC), "kill", "wait"]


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


def test_the_work_dir_is_one_the_sandbox_will_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root image's default working directory must be mountable."""
    import runpy

    from ge_core import plugin_exec

    monkeypatch.setenv("HOME", "/root")
    found = str(runpy.run_path(plugin_exec.__file__)["WORK_DIR"])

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


#: Sessions trimmed from stored production runs (long strings cut, every event kept):
#: codex a84884a4 (a lead and two subagents) and claude-code 570c6d9a (the same).
PLUGIN_SESSIONS = Path(__file__).parent / "data" / "plugin_sessions"
#: What Harbor's own agents count in those sessions, summed (context_counts.py).
CODEX_SESSIONS_USAGE = {
    "input_tokens": 3_002_403,
    "cached_input_tokens": 2_869_760,
    "output_tokens": 21_024,
}
CLAUDE_SESSIONS_USAGE = {
    "input_tokens": 5_203_374,
    "cached_input_tokens": 4_979_458,
    "output_tokens": 62_185,
}
COPY_CODEX_SESSIONS = (
    "import shutil\n"
    f"shutil.copytree({str(PLUGIN_SESSIONS / 'codex' / 'home' / '.codex')!r},"
    " home / '.codex', dirs_exist_ok=True)\n"
)


def _lead_events(cli: str) -> list[dict]:
    """The stdout events the trimmed run printed: the lead session's usage only."""
    path = PLUGIN_SESSIONS / cli / "stdout.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


async def test_usage_counts_every_codex_agent_session(tmp_path: Path) -> None:
    """`codex exec --json` reports only the lead's turns; the usage recorded is every
    session's, as Harbor's codex agent counts each subagent rollout."""
    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=COPY_CODEX_SESSIONS,
        events=_lead_events("codex"),
    )

    assert parse_usage(PLUGIN_SESSIONS / "codex" / "stdout.jsonl")["input_tokens"] == (
        831_715
    )
    assert result.usage == CODEX_SESSIONS_USAGE


def test_usage_counts_every_claude_agent_session(tmp_path: Path) -> None:
    """Claude's `result` usage covers the lead's turns; the sessions under the
    claude-code row's globs, subagents included, sum to the run's real spend."""
    from ge_core.pinned_clis import pinned_cli
    from ge_core.plugin_exec import _conversion, convert_traces, session_usage

    row = pinned_cli("claude-code")
    assert row is not None and row.run is not None
    conversion = _conversion(row.run, "claude-sonnet-5-5", tmp_path)
    assert conversion is not None
    logs = tmp_path / "logs"
    logs.mkdir()

    conversions = convert_traces(
        PLUGIN_SESSIONS / "claude" / "home", logs, row.run.traces, conversion
    )

    assert len(conversions) == 3
    assert parse_usage(PLUGIN_SESSIONS / "claude" / "stdout.jsonl")["input_tokens"] == (
        211_452
    )
    assert session_usage(conversions) == CLAUDE_SESSIONS_USAGE
    for converted in conversions.values():
        if converted.trajectory is not None:
            shutil.rmtree(converted.trajectory.parent)


#: A Grok 4.7 code-review session, trimmed and masked (`grok_live/README.md`).
GROK_SESSION = Path(__file__).parent / "data" / "grok_live" / "chat_history.jsonl"
#: grok 1.0.62's recorded `--output-format streaming-json` stdout.
GROK_STREAM = Path(__file__).parent / "fixtures" / "grok-build-1.0.62-stream.txt"


def test_a_grok_session_converts_to_atif_with_the_runs_usage(tmp_path: Path) -> None:
    """Harbor's grok-build agent, built after grok exited, converts the session grok
    named itself, and takes the run's counts from the stdout's `end` event."""
    from ge_core.pinned_clis import pinned_cli
    from ge_core.plugin_exec import _conversion, convert_traces, session_usage

    row = pinned_cli("grok-build")
    assert row is not None and row.run is not None
    home, logs = tmp_path / "home", tmp_path / "logs"
    session = home / ".grok/sessions/%2Fwork/0eb04cd2-582d-4bde-88e7-d21d293d682e"
    session.mkdir(parents=True)
    shutil.copy(GROK_SESSION, session / "chat_history.jsonl")
    logs.mkdir()
    shutil.copy(GROK_STREAM, logs / "stdout.jsonl")
    conversion = _conversion(
        row.run, "grok-4.7-build-fast", tmp_path, events=logs / "stdout.jsonl"
    )
    assert conversion is not None

    conversions = convert_traces(home, logs, row.run.traces, conversion)

    try:
        (converted,) = conversions.values()
        assert converted.trajectory is not None
        trajectory = json.loads(converted.trajectory.read_text())
        assert trajectory["agent"]["name"] == "grok-build"
        assert trajectory["steps"][-1]["message"] == (
            "/workspace/review/findings.compliance.json holds 0 findings."
        )
        assert session_usage(conversions) == {
            "input_tokens": 75_150 + 1_131_264,
            "cached_input_tokens": 1_131_264,
            "output_tokens": 2_457,
        }
    finally:
        for found in conversions.values():
            if found.trajectory is not None:
                shutil.rmtree(found.trajectory.parent)


def test_an_empty_report_takes_the_reason_from_the_harness_projector(
    tmp_path: Path,
) -> None:
    """grok streams its words as text chunks no branch reads; the harness's live
    projector joins them, so a run with no report still says why, also when it was
    stopped before its `end` event."""
    from ge_core.plugin_exec import last_message

    lines = GROK_STREAM.read_text().splitlines()
    last_text = max(i for i, line in enumerate(lines) if '"type":"text"' in line)
    stopped = tmp_path / "stdout.jsonl"
    stopped.write_text("\n".join(lines[: last_text + 1]) + "\n")
    words = "/workspace/review/findings.security.json holds 0 findings."

    assert last_message(GROK_STREAM, harness="grok-build") == words
    assert last_message(stopped, harness="grok-build") == words
    assert last_message(GROK_STREAM) is None


async def test_a_killed_cli_still_records_its_sessions_usage(tmp_path: Path) -> None:
    """A CLI killed mid-run (exit 137, bf114093) prints no usage event; what its
    sessions spent is still recorded."""
    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        exit_code=137,
        report=False,
        then=COPY_CODEX_SESSIONS,
        events=[{"type": "thread.started", "thread_id": "t1"}],
    )

    assert result.exit_code == 137
    assert result.usage == CODEX_SESSIONS_USAGE


async def test_a_session_that_fails_to_convert_makes_usage_unknown(
    tmp_path: Path,
) -> None:
    """One session Harbor cannot read leaves the run's usage unknown, never a partial
    sum, and that session keeps its failure receipt."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    broken = (
        COPY_CODEX_SESSIONS
        + f"(home / {'.codex/sessions/2026/10/15/rollout-broken.jsonl'!r})"
        ".write_text('not json\\n')\n"
    )

    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=broken,
        events=_lead_events("codex"),
        traces=store,
    )

    assert result.usage is None
    kept = _kept(tmp_path / "bucket")
    assert "home/.codex/sessions/2026/10/15/rollout-broken.jsonl.atif-status.json" in (
        kept
    )


async def test_each_session_is_converted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The conversion that gives the usage also gives the kept trajectory: Harbor
    reads each session once per run."""
    from ge_core import plugin_exec

    calls: list[str] = []
    real = plugin_exec.harbor_conversion

    def counted(path, identity, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Harbor's conversion, recorded."""
        calls.append(path.name)
        return real(path, identity, **kwargs)

    monkeypatch.setattr(plugin_exec, "harbor_conversion", counted)
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=COPY_CODEX_SESSIONS,
        events=_lead_events("codex"),
        traces=store,
    )

    assert sorted(calls) == sorted(set(calls)) and len(calls) == 3
    kept = _kept(tmp_path / "bucket")
    assert sum(name.endswith(".trajectory.json") for name in kept) == 3


async def test_usage_never_falls_below_what_the_cli_itself_reported(
    tmp_path: Path,
) -> None:
    """Security review (2026-10-18): sessions live in the agent's HOME, so a trimmed one
    cannot record less than the lead's own stdout counts, which it cannot reach."""
    lead = {"input_tokens": 9_000_000, "cached_input_tokens": 100, "output_tokens": 50}

    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=COPY_CODEX_SESSIONS,
        events=[{"type": "turn.completed", "usage": lead}],
    )

    assert result.usage == {
        "input_tokens": 9_000_000,
        "cached_input_tokens": CODEX_SESSIONS_USAGE["cached_input_tokens"],
        "output_tokens": CODEX_SESSIONS_USAGE["output_tokens"],
    }


async def test_a_run_cancelled_midway_through_conversion_leaves_no_harbor_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gitar (PR 1051): sessions converted before a cancellation are still the run's to
    clean, so no `harbor-*` copy of a session outlives it in the work folder."""
    from ge_core import plugin_exec

    real = plugin_exec.harbor_conversion
    calls: list[str] = []

    def cancelled_second(path, identity, **kwargs):  # noqa: ANN001, ANN003, ANN202
        """Convert the first session, then stop as a cancelled task does."""
        calls.append(path.name)
        if len(calls) == 2:
            raise asyncio.CancelledError
        return real(path, identity, **kwargs)

    monkeypatch.setattr(plugin_exec, "harbor_conversion", cancelled_second)

    with pytest.raises(asyncio.CancelledError):
        await _run(
            tmp_path,
            CredentialKind.SIGNIN,
            then=COPY_CODEX_SESSIONS,
            events=_lead_events("codex"),
        )

    assert len(calls) == 2
    assert list((tmp_path / "work").glob("harbor-*")) == []


@pytest.mark.parametrize("event_source", ["explicit", "home", "absent"])
def test_conversion_forwards_run_metadata_and_resolves_event_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event_source: str
) -> None:
    """Both conversion adapters preserve the row as one configuration and resolve only
    the per-call event source, with an explicit stream taking precedence over HOME."""
    from ge_core import plugin_exec
    from ge_core.pinned_clis import PluginRun, pinned_cli

    row = pinned_cli("antigravity-cli")
    assert row is not None and row.run is not None
    run = dataclasses.replace(
        row.run,
        harbor_logs="custom/logs",
        harbor_source="native.jsonl",
        harbor_filename="renamed.jsonl",
        event_trace="custom/events.jsonl",
        harbor_stream="auxiliary.jsonl",
    )
    assert run.event_trace is not None
    home = tmp_path / "home" if event_source != "absent" else None
    events = tmp_path / "stdout.jsonl" if event_source == "explicit" else None
    expected_events = events or (home / run.event_trace if home else None)
    source, identity = tmp_path / "native.jsonl", (1, 2)
    converted = plugin_exec.Converted(tmp_path / "trajectory.json", 18, 3, 2)
    calls = []

    def convert(
        path: Path,
        found_identity: tuple[int, int],
        *,
        run: PluginRun,
        model: str,
        scratch: Path,
        events: Path | None,
        project: Path | None,
    ) -> plugin_exec.Converted:
        """Record the metadata and per-call context delivered for conversion."""
        assert project is None  # a vendor CLI's row runs no project
        calls.append((path, found_identity, run, model, scratch, events))
        return converted

    monkeypatch.setattr(plugin_exec, "harbor_conversion", convert)
    for factory in (plugin_exec._conversion, plugin_exec._converter):
        conversion = factory(run, "gemini-4-argon", tmp_path, home=home, events=events)
        assert conversion is not None
        result = conversion(source, identity)
        assert result is (
            converted if factory is plugin_exec._conversion else converted.trajectory
        )
    assert (
        calls
        == [(source, identity, run, "gemini-4-argon", tmp_path, expected_events)] * 2
    )
    assert all(call[2] is run for call in calls)


@pytest.mark.parametrize("home_stream", [False, True])
@pytest.mark.parametrize("session_count", [1, 2])
async def test_agy_conversion_selects_transcripts_and_maps_native_usage(
    tmp_path: Path, home_stream: bool, session_count: int
) -> None:
    """AGY's run stream counts once across every exported session; native transcripts
    and raw stream traces remain retained with each transcript's ATIF."""
    from ge_core.pinned_clis import pinned_cli
    from ge_core.plugin_exec import (
        _conversion,
        convert_traces,
        session_usage,
        store_traces,
    )

    row = pinned_cli("antigravity-cli")
    assert row is not None and row.run is not None and row.run.event_trace
    home, logs = tmp_path / "home", tmp_path / "logs"
    logs.mkdir()
    transcripts = [
        home / f".gemini/antigravity-cli/brain/thread-{i}/transcript_full.jsonl"
        for i in range(session_count)
    ]
    for transcript in transcripts:
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "synthetic-private-credential-12345",
                }
            )
            + "\n"
        )
    stream = home / row.run.event_trace
    stream.write_text(
        json.dumps(
            {
                "event": "result",
                "result": {
                    "usage": {
                        "input_tokens": 15,
                        "cache_read_tokens": 3,
                        "output_tokens": 2,
                    }
                },
            }
        )
        + "\n"
    )
    events = logs / "stdout.jsonl"
    events.write_text(stream.read_text())
    conversion = _conversion(
        row.run,
        "gemini-4-argon",
        tmp_path,
        **({"home": home} if home_stream else {"events": events}),
    )
    assert conversion is not None
    conversions = convert_traces(home, logs, row.run.traces, conversion)
    try:
        assert len(conversions) == session_count
        assert session_usage(conversions) == {
            "input_tokens": 18,
            "cached_input_tokens": 3,
            "output_tokens": 2,
        }
        store = LocalNamedObjectStore(tmp_path / "bucket")
        await store_traces(
            uuid4(),
            home=home,
            logs=logs,
            globs=row.run.traces,
            material=("synthetic-private-credential-12345",),
            store=store,
            conversions=conversions,
        )
        kept = _kept(tmp_path / "bucket")
        for transcript in transcripts:
            name = "home/" + transcript.relative_to(home).as_posix()
            trajectory = json.loads(kept[name + ".trajectory.json"])
            assert trajectory["steps"][0]["message"] == "[redacted:credential]"
            assert trajectory["final_metrics"]["total_prompt_tokens"] == 18
        assert "home/.gemini/antigravity-cli/stream.jsonl" in kept
        assert not any(name.endswith(".atif-status.json") for name in kept)
    finally:
        for converted in conversions.values():
            if converted.trajectory is not None:
                shutil.rmtree(converted.trajectory.parent)


@pytest.mark.parametrize("failed", [False, True])
def test_shared_usage_source_keeps_failed_or_incomplete_sessions_unknown(
    failed: bool,
) -> None:
    """A shared usage source cannot hide another session's missing counts or failure."""
    from ge_core.plugin_exec import Converted, session_usage

    shared = Converted(None, 18, 3, 2, usage_source=(1, 10))
    broken = (
        dataclasses.replace(shared, error="ValueError")
        if failed
        else dataclasses.replace(shared, cached=None)
    )
    assert session_usage({(1, 1): shared, (1, 2): broken}) is None


def test_agy_converter_unwraps_only_selected_native_transcripts(tmp_path: Path) -> None:
    """Conversation exports skip AGY's stream source without dereferencing a filtered
    conversion, and provide the home stream to Harbor's renamed transcript."""
    from ge_core.pinned_clis import pinned_cli
    from ge_core.plugin_exec import _converter

    row = pinned_cli("antigravity-cli")
    assert row is not None and row.run is not None and row.run.event_trace
    home = tmp_path / "home"
    stream = home / row.run.event_trace
    stream.parent.mkdir(parents=True)
    stream.write_text("{}\n")
    conversion = _converter(row.run, "gemini-4-argon", tmp_path, home=home)
    assert conversion is not None
    info = stream.stat()
    assert conversion(stream, (info.st_dev, info.st_ino)) is None
    assert list(tmp_path.glob("harbor-*")) == []


async def test_optional_agy_stream_limit_keeps_run_usage_and_trajectories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capped auxiliary stream preserves valid session ATIFs and known stdout usage
    in the one-shot result, including when two transcripts share that stream."""
    from ge_core import plugin_atif, plugin_exec
    from ge_core.pinned_clis import pinned_cli

    codex, agy = pinned_cli("codex"), pinned_cli("antigravity-cli")
    assert codex is not None and codex.run is not None
    assert agy is not None and agy.run is not None
    adapted = dataclasses.replace(
        codex,
        run=dataclasses.replace(
            codex.run,
            traces=agy.run.traces,
            harbor_agent=agy.run.harbor_agent,
            harbor_logs=agy.run.harbor_logs,
            harbor_source=agy.run.harbor_source,
            harbor_filename=agy.run.harbor_filename,
            harbor_stream=agy.run.harbor_stream,
        ),
    )
    monkeypatch.setattr(
        plugin_exec,
        "pinned_cli",
        lambda name: adapted if name == "codex" else pinned_cli(name),
    )
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 4096)
    transcript = (
        json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Finished"})
        + "\n"
    )
    write_transcripts = (
        "for index in range(2):\n"
        "    transcript = (home / '.gemini/antigravity-cli/brain' / "
        "f'thread-{index}/transcript_full.jsonl')\n"
        "    transcript.parent.mkdir(parents=True)\n"
        f"    transcript.write_text({transcript!r})\n"
    )
    store = LocalNamedObjectStore(tmp_path / "bucket")
    result, _, _ = await _run(
        tmp_path,
        CredentialKind.SIGNIN,
        then=write_transcripts,
        events=[
            {"event": "step_update", "content": "x" * 5000},
            {
                "event": "result",
                "result": {
                    "usage": {
                        "input_tokens": 15,
                        "cache_read_tokens": 3,
                        "output_tokens": 2,
                    }
                },
            },
        ],
        traces=store,
    )
    assert result.error is None
    assert result.report is not None
    assert result.usage == {
        "input_tokens": 18,
        "cached_input_tokens": 3,
        "output_tokens": 2,
    }
    kept = _kept(tmp_path / "bucket")
    assert sum(name.endswith(".trajectory.json") for name in kept) == 2
    assert not any(name.endswith(".atif-status.json") for name in kept)


#: A key as a run's own files hold one; scrubbed before any agent reads it.
LEAKED = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
#: A run file as the worker lists it, from a real multi-step trial folder.
TRIAL_FILE = "files/877351a2/sha256-877351a28a__Xz47WCp/steps/review/agent/log.txt"


async def _listed(storage: LocalFileStorage, rows: dict[str, bytes]) -> bytes:
    """The worker's list of *rows*, each file stored raw as its tree holds it."""
    entries = []
    for path, body in rows.items():
        stored = await storage.put_bytes(body)
        entries.append(LayerEntry(path, stored.digest, len(body)))
    return encode_layer_manifest(entries)


async def test_the_job_scrubs_each_listed_run_file_into_the_inputs(
    tmp_path: Path,
) -> None:
    """Raw stored bytes reach HOME scrubbed, and the list itself never does."""
    storage = LocalFileStorage(tmp_path / "cas")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / RUN_FILES_LIST).write_bytes(
        await _listed(storage, {TRIAL_FILE: f"token {LEAKED}\n".encode()})
    )

    await stage_run_files(storage, inputs)

    staged = (inputs / TRIAL_FILE).read_bytes()
    assert LEAKED.encode() not in staged
    assert staged.startswith(b"token ")
    assert not (inputs / RUN_FILES_LIST).exists()


async def test_a_listed_file_the_route_refuses_stays_out_of_the_inputs(
    tmp_path: Path,
) -> None:
    """A compressed file named innocently is found by its bytes and left out, so
    the agent's fetch reports it as refused, as a download would be."""
    storage = LocalFileStorage(tmp_path / "cas")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    path = "files/877351a2/sha256-877351a28a__Xz47WCp/agent/renamed.txt"
    (inputs / RUN_FILES_LIST).write_bytes(
        await _listed(storage, {path: b"\x1f\x8b\x08\x00compressed"})
    )

    await stage_run_files(storage, inputs)

    assert not (inputs / path).exists()


async def test_a_run_with_no_listed_files_stages_nothing(tmp_path: Path) -> None:
    """A comparison records reports alone, and those arrive with the skill."""
    inputs = tmp_path / "inputs"
    inputs.mkdir()

    await stage_run_files(LocalFileStorage(tmp_path / "cas"), inputs)

    assert list(inputs.iterdir()) == []


async def test_an_unreadable_listed_file_fails_the_run(tmp_path: Path) -> None:
    """Evidence that cannot be read ends the run rather than going missing quietly."""
    storage = LocalFileStorage(tmp_path / "cas")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    entry = LayerEntry(TRIAL_FILE, "sha256:" + "0" * 64, 5)
    (inputs / RUN_FILES_LIST).write_bytes(encode_layer_manifest([entry]))

    with pytest.raises(OSError):
        await stage_run_files(storage, inputs)


async def test_stage_inputs_gives_the_agent_files_where_the_list_named_them(
    tmp_path: Path,
) -> None:
    """Through the overlay as the worker publishes it, run files land in HOME."""
    storage = LocalFileStorage(tmp_path / "cas")
    found = _shipped()
    body = await _listed(storage, {TRIAL_FILE: f"token {LEAKED}\n".encode()})
    stored = await storage.put_bytes(body)
    reference = await publish_skill(
        found, storage, [LayerEntry(RUN_FILES_LIST, stored.digest, len(body))]
    )
    home = tmp_path / "home"
    home.mkdir()

    inputs = await stage_inputs(storage, skill_reference_parts(reference), found, home)

    assert LEAKED.encode() not in (inputs / TRIAL_FILE).read_bytes()
    assert not (inputs / RUN_FILES_LIST).exists()


def test_the_execution_timeout_holds_staging() -> None:
    """Staging moved into the execution, so its allowance moved there too."""
    found = _shipped()

    assert execution_timeout(found) == (
        found.manifest.agent_timeout_sec + FINISH_RESERVE_SEC + STAGE_RESERVE_SEC
    )


#: The three files Harbor's runner wrote for one toy deep-agent run, and its project
#: (`data/langgraph_live/README.md`).
LANGGRAPH_RUN = Path(__file__).parent / "data" / "langgraph_live"
#: The folder a runner row's `{run_dir}` names, where its trace globs look.
RUN_DIR = "harness-run"


def _langgraph_home(tmp_path: Path) -> tuple[Path, Path]:
    """A HOME holding what the runner wrote, and the project it ran."""
    home = tmp_path / "home"
    (home / RUN_DIR).mkdir(parents=True)
    for name in ("result.json", "subagents.json", "summary.json"):
        shutil.copy(LANGGRAPH_RUN / name, home / RUN_DIR / name)
    project = home / "langgraph" / "toy-agent"
    shutil.copytree(LANGGRAPH_RUN / "toy-agent", project)
    return home, project


def test_a_langgraph_run_converts_through_harbor_with_its_subagent_and_usage(
    tmp_path: Path,
) -> None:
    """Harbor's langgraph agent, built after the run from only its logs, a model and
    the project, makes a valid ATIF trajectory of the coordinator's `result.json` with
    the subagent's own steps embedded, and the run's usage from `summary.json`."""
    from harbor.utils.trajectory_validator import validate_trajectory

    from ge_core.plugin_exec import harbor_conversion

    row = pinned_cli("langgraph")
    assert row is not None and row.run is not None
    home, project = _langgraph_home(tmp_path)
    result = home / RUN_DIR / "result.json"
    info = result.stat()

    converted = harbor_conversion(
        result,
        (info.st_dev, info.st_ino),
        run=row.run,
        model="claude-x",
        scratch=tmp_path,
        project=project,
    )

    assert converted is not None and converted.trajectory is not None
    try:
        trajectory = json.loads(converted.trajectory.read_text())
        assert validate_trajectory(trajectory)
        assert trajectory["agent"]["name"] == "langgraph"
        assert [step["source"] for step in trajectory["steps"]] == [
            "user",
            "agent",
            "agent",
            "agent",
        ]
        [subagent] = trajectory["subagent_trajectories"]
        assert subagent["agent"]["name"] == "researcher"
        assert [
            call["function_name"]
            for step in subagent["steps"]
            for call in step.get("tool_calls", [])
        ] == ["lookup_advisory"]
        # The coordinator's `task` result points at the subagent that did the work.
        assert trajectory["steps"][1]["observation"]["results"][0][
            "subagent_trajectory_ref"
        ] == [{"trajectory_id": subagent["trajectory_id"]}]
        # Five model calls, two of them the subagent's: all in the run's counts.
        assert (converted.input, converted.cached, converted.output) == (
            19_560,
            0,
            386,
        )
    finally:
        shutil.rmtree(converted.trajectory.parent)


def test_a_sibling_over_the_atif_bound_is_left_out_not_the_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Siblings are the agent's own files, bounded as the trace is; one too large costs
    its part of the trajectory (the subagents), never the whole conversion."""
    from ge_core import plugin_atif
    from ge_core.plugin_exec import harbor_conversion

    row = pinned_cli("langgraph")
    assert row is not None and row.run is not None
    home, project = _langgraph_home(tmp_path)
    result = home / RUN_DIR / "result.json"
    padded = json.loads((home / RUN_DIR / "subagents.json").read_text())
    padded[0]["padding"] = "x" * 4096
    (home / RUN_DIR / "subagents.json").write_text(json.dumps(padded))
    monkeypatch.setattr(plugin_atif, "MAX_ATIF_BYTES", 4000)
    info = result.stat()

    converted = harbor_conversion(
        result,
        (info.st_dev, info.st_ino),
        run=row.run,
        model="claude-x",
        scratch=tmp_path,
        project=project,
    )

    assert converted is not None and converted.trajectory is not None
    try:
        trajectory = json.loads(converted.trajectory.read_text())
        assert trajectory.get("subagent_trajectories") is None
        assert [step["source"] for step in trajectory["steps"]][0] == "user"
    finally:
        shutil.rmtree(converted.trajectory.parent)


def test_a_sibling_that_is_a_link_is_never_followed(tmp_path: Path) -> None:
    """The agent writes beside its trace; a link there could name any file the trusted
    side can read, so only a regular file under the trace's folder is copied."""
    from ge_core.plugin_exec import harbor_conversion

    row = pinned_cli("langgraph")
    assert row is not None and row.run is not None
    home, project = _langgraph_home(tmp_path)
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps([{"tool_call_id": "stolen"}]))
    (home / RUN_DIR / "subagents.json").unlink()
    (home / RUN_DIR / "subagents.json").symlink_to(secret)
    result = home / RUN_DIR / "result.json"
    info = result.stat()

    converted = harbor_conversion(
        result,
        (info.st_dev, info.st_ino),
        run=row.run,
        model="claude-x",
        scratch=tmp_path,
        project=project,
    )

    assert converted is not None and converted.trajectory is not None
    try:
        trajectory = json.loads(converted.trajectory.read_text())
        assert trajectory.get("subagent_trajectories") is None
    finally:
        shutil.rmtree(converted.trajectory.parent)


def _fake_langgraph_runner(tmp_path: Path) -> tuple[Path, Path]:
    """A runner that records what it saw in `seen.json`, then writes the three files a
    real run writes where its argv names them, and the project beside them."""
    seen = tmp_path / "seen.json"
    binary = tmp_path / "bin" / "python"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, shutil, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "flags = {a: argv[i + 1] for i, a in enumerate(argv) if a.startswith('--')}\n"
        "project = Path(flags['--project-dir'])\n"
        f"fixtures = Path({str(LANGGRAPH_RUN)!r})\n"
        "shutil.copytree(fixtures / 'toy-agent', project, dirs_exist_ok=True)\n"
        "out = Path(flags['--result-path']).parent\n"
        "for name in ('result.json', 'subagents.json', 'summary.json'):\n"
        "    shutil.copy(fixtures / name, out / name)\n"
        f"Path({str(seen)!r}).write_text(json.dumps({{\n"
        "    'argv': argv,\n"
        "    'prompt': Path(flags['--instruction-file']).read_text(),\n"
        "    'api_key': os.environ.get('ANTHROPIC_API_KEY'),\n"
        "    'base_url': os.environ.get('ANTHROPIC_BASE_URL'),\n"
        "    'openai_key': os.environ.get('OPENAI_API_KEY'),\n"
        "    'home': os.environ['HOME'], 'cwd': os.getcwd(),\n"
        "}))\n"
    )
    binary.chmod(0o755)
    return binary, seen


async def _langgraph_run(
    tmp_path: Path, *, traces: LocalNamedObjectStore | None = None
) -> tuple[PluginResult, dict, dict]:
    """One run of the langgraph row against the fake runner, with an API key routed
    through the gateway: its result, what the runner saw, the sandbox's flags."""
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    binary, seen = _fake_langgraph_runner(tmp_path)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.API_KEY).model_copy(
        update={
            "cli": "langgraph",
            "model": "claude-x",
            "effort": None,
            "gateway_base_url": "https://gateway.example",
        }
    )
    result = await run_plugin(
        order,
        found=_with_check(found, ()),
        storage=storage,
        secret="gateway-key-1234",
        work=tmp_path / "work",
        binary=binary,
        launcher=launcher,
        traces=traces,
    )
    flags = json.loads((tmp_path / "launch.json").read_text())["flags"]
    return result, json.loads(seen.read_text()), {"flags": flags}


async def test_a_langgraph_run_reaches_the_gateway_and_never_carries_a_key_in_its_env(
    tmp_path: Path,
) -> None:
    """The runner is given the gateway's address in its environment and its key through
    the private key file, never as an env flag or in argv; its model is addressed in
    the protocol the row speaks, and its prompt is a file in HOME."""
    result, seen, launch = await _langgraph_run(tmp_path)

    assert (result.exit_code, result.error) == (0, None)
    assert seen["base_url"] == "https://gateway.example"
    assert seen["api_key"] == "gateway-key-1234"
    assert seen["openai_key"] is None
    env_flags = [f for f in launch["flags"] if "=" in f and not f.startswith("type=")]
    assert "ANTHROPIC_BASE_URL=https://gateway.example" in env_flags
    assert not any("gateway-key-1234" in flag for flag in launch["flags"])
    assert not any(flag.startswith("ANTHROPIC_API_KEY=") for flag in env_flags)
    assert not any("gateway-key-1234" in part for part in seen["argv"])
    argv = seen["argv"]
    assert argv[argv.index("--model") + 1] == "anthropic:claude-x"
    assert argv[argv.index("--project-dir") + 1].startswith(seen["home"])
    assert argv[argv.index("--instruction-file") + 1].startswith(seen["home"])
    assert "analyze" in seen["prompt"].lower()
    assert seen["cwd"] == seen["home"]


def test_a_graph_runs_from_the_include_folder_holding_its_config(
    tmp_path: Path,
) -> None:
    """`publish_skill` nests an include under its name, so the project is that folder
    and not the skill's root, where the runner would find no `langgraph.json`."""
    row = pinned_cli("langgraph")
    assert row is not None and row.run is not None
    (tmp_path / "graph").mkdir()
    (tmp_path / "graph" / "langgraph.json").write_text("{}")
    (tmp_path / "scripts").mkdir()

    assert graph_project(tmp_path, row.run) == tmp_path / "graph"


async def test_a_langgraph_run_reports_what_its_summary_and_subagents_cost(
    tmp_path: Path,
) -> None:
    """Usage is Harbor's reading of the run's own `summary.json`: the coordinator's
    calls and the subagent's, from the conversion made after the runner exits."""
    result, _, _ = await _langgraph_run(tmp_path)

    assert result.usage == {
        "input_tokens": 19_560,
        "cached_input_tokens": 0,
        "output_tokens": 386,
    }


async def test_a_langgraph_run_keeps_its_files_and_the_trajectory_by_the_result(
    tmp_path: Path,
) -> None:
    """Every file the runner wrote is kept as a trace, and the trajectory Harbor made of
    `result.json` is kept beside it, with the subagent's steps in it."""
    store = LocalNamedObjectStore(tmp_path / "bucket")

    await _langgraph_run(tmp_path, traces=store)

    kept = _kept(tmp_path / "bucket")
    for name in ("result.json", "subagents.json", "summary.json"):
        assert f"home/{RUN_DIR}/{name}" in kept
    trajectory = json.loads(kept[f"home/{RUN_DIR}/result.json.trajectory.json"])
    assert [t["agent"]["name"] for t in trajectory["subagent_trajectories"]] == [
        "researcher"
    ]


def test_on_the_batch_lane_a_role_runs_in_a_container_of_the_runs_image(
    tmp_path: Path,
) -> None:
    """`docker run` mirrors `sandbox do`: HOME bound at its path as the workdir, only
    the given env, and the bridge network (the VM drops metadata traffic) or none."""
    from ge_core.plugin_exec import DockerSandbox, sandboxed

    home = tmp_path / "home"
    image = "us-east1-docker.pkg.dev/p/ge/plugin-run@sha256:" + "c" * 64
    argv = sandboxed(
        ["/opt/ge/clis/claude", "-p", "go"],
        home=home,
        env={"HOME": str(home)},
        launcher=DockerSandbox(image),
    )
    assert argv[:4] == ["docker", "run", "--rm", "--init"]
    assert argv[argv.index("--network") + 1] == "bridge"
    assert f"type=bind,source={home},destination={home}" in argv
    assert argv[argv.index("--workdir") + 1] == str(home)
    assert argv[argv.index("--entrypoint") + 1] == "/opt/ge/clis/claude"
    assert argv[-3:] == [image, "-p", "go"]
    assert argv[argv.index("--env") + 1] == f"HOME={home}"
    closed = sandboxed(
        ["/bin/true"], home=home, env={}, launcher=DockerSandbox(image), egress=False
    )
    assert closed[closed.index("--network") + 1] == "none"


@pytest.mark.parametrize("init", [True, False])
def test_a_docker_role_runs_under_dockers_init_exactly_when_the_lane_setting_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, init: bool
) -> None:
    """`docker run` passes `--init` exactly when `DOCKER_ROLE_INIT` is set; the
    alert-triage eval's `main` reads the same setting."""
    from ge_core import plugin_exec

    monkeypatch.setattr(plugin_exec, "DOCKER_ROLE_INIT", init)
    argv = plugin_exec.sandboxed(
        ["/bin/true"], home=tmp_path, env={}, launcher=plugin_exec.DockerSandbox("i")
    )
    assert ("--init" in argv) is init


def test_the_sandbox_is_docker_only_when_the_batch_lane_names_an_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cloud Run's launcher stays the default; the Batch job's image env switches it."""
    from ge_core.adapters.batch_plugin_jobs import SANDBOX_IMAGE_ENV
    from ge_core.plugin_exec import SANDBOX, DockerSandbox, sandbox_launcher

    monkeypatch.delenv(SANDBOX_IMAGE_ENV, raising=False)
    assert sandbox_launcher() == SANDBOX
    monkeypatch.setenv(SANDBOX_IMAGE_ENV, "img@sha256:" + "d" * 64)
    assert sandbox_launcher() == DockerSandbox("img@sha256:" + "d" * 64)


async def test_stopping_a_docker_role_kills_its_container_not_only_the_client(
    tmp_path, monkeypatch
):
    """SIGKILL to `docker run` leaves its container running under dockerd, so a stopped
    role also `docker kill`s its named container (PR 1773 review)."""
    from ge_core.plugin_exec import DockerSandbox, _stop, sandboxed

    calls = tmp_path / "docker-calls"
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(
        f'#!/bin/sh\necho "$@" >> {calls}\n[ "$1" = run ] && exec sleep 60\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    launch = sandboxed(
        ["claude", "-p", "x"], home=tmp_path, env={}, launcher=DockerSandbox("img")
    )
    name = launch[launch.index("--name") + 1]
    process = await asyncio.create_subprocess_exec(*launch)
    await asyncio.sleep(0.2)
    await _stop(process, launch)
    assert process.returncode is not None
    assert f"kill {name}" in calls.read_text().splitlines()


async def test_a_run_cancelled_while_its_agent_works_stops_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel during the agent's wait stops it as a timeout does, so a Docker role's
    container is killed too, as at the prepare and check launches (PR 1773 review)."""
    from ge_core import plugin_exec

    started, stopped = tmp_path / "started", []
    real_stop = plugin_exec._stop

    async def record(process, launch):  # noqa: ANN001, ANN202
        """Note the stop, then stop as the code does."""
        stopped.append(launch)
        await real_stop(process, launch)

    monkeypatch.setattr(plugin_exec, "_stop", record)
    task = asyncio.create_task(
        _run(
            tmp_path,
            CredentialKind.SIGNIN,
            then=f"import pathlib, time; pathlib.Path({str(started)!r}).touch()\n"
            "time.sleep(30)\n",
        )
    )
    for _ in range(200):
        if started.exists():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert started.exists() and len(stopped) == 1


class _CreateOnlyBucket(LocalNamedObjectStore):
    """A store matching `roles/storage.objectCreator`: refuses any overwrite."""

    async def write(self, name: str, data: bytes) -> None:
        """Create *name*, failing if an object already exists there."""
        if await self.exists(name):
            raise PermissionError(f"cannot overwrite {name}")
        await super().write(name, data)


async def test_live_relay_streams_role_output_while_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Role stdout and stderr reach the live relay masked before the process exits,
    using create-only writes under `plugin_live_prefix`."""
    from ge_core.live import vm
    from ge_core.live_relay import LiveRelayReader, plugin_live_prefix

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0.05)
    api_key = "sk-live-secret-9999"
    release = tmp_path / "release"
    store = _CreateOnlyBucket(tmp_path / "bucket")
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    first_event = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "id": "i1",
                "type": "agent_message",
                "text": f"mid-run with {api_key}",
            },
        }
    )
    script = (
        f"print({first_event!r}, flush=True)\n"
        f"print('err mid-run {api_key}', file=sys.stderr, flush=True)\n"
        "import time\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    time.sleep(0.05)\n"
    )
    binary, _ = _fake_codex(tmp_path, then=script)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.API_KEY).model_copy(
        update={"gateway_base_url": "https://gateway.example"}
    )
    task = asyncio.create_task(
        run_plugin(
            order,
            found=found,
            storage=storage,
            secret=api_key,
            work=tmp_path / "work",
            binary=binary,
            launcher=launcher,
            traces=store,
        )
    )
    reader = LiveRelayReader(store, prefix=plugin_live_prefix(order.analysis_id))
    steps: list[dict] = []
    err_steps: list[dict] = []
    try:
        for _ in range(100):
            steps, _ = await reader.steps("default", after_sequence=0, after_step=0)
            err_steps, _ = await reader.steps(
                "default.stderr", after_sequence=0, after_step=0
            )
            if steps and err_steps:
                break
            await asyncio.sleep(0.05)
        assert not task.done(), "live output must arrive before the role exits"
        assert steps and any("mid-run with" in s["message"] for s in steps)
        assert all(api_key not in json.dumps(s) for s in steps)
        assert err_steps and any("err mid-run" in s["message"] for s in err_steps)
        assert all(api_key not in json.dumps(s) for s in err_steps)
    finally:
        release.touch()
        await task


async def test_a_timed_out_role_keeps_its_live_relay_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role killed at its timeout flushes the lines it printed into the live relay."""
    from ge_core.live import plugin_role, vm
    from ge_core.live_relay import LiveRelayReader, plugin_live_prefix

    printed = asyncio.Event()

    async def on_ready(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Mark that the fake CLI has flushed its line before timeout fires."""
        printed.set()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(on_ready, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]

    async def timeout_after_print(
        _process: asyncio.subprocess.Process, _timeout: float
    ) -> int:
        """Expire deterministically only after the fake CLI has printed and flushed."""
        await asyncio.wait_for(printed.wait(), timeout=10.0)
        raise TimeoutError

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 60.0)
    monkeypatch.setattr(plugin_role, "_wait_for_exit", timeout_after_print)
    store = _CreateOnlyBucket(tmp_path / "bucket")
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    line = json.dumps(
        {
            "type": "item.completed",
            "item": {"id": "i1", "type": "agent_message", "text": "before kill"},
        }
    )
    script = (
        f"print({line!r}, flush=True)\n"
        "import socket, time\n"
        f"with socket.create_connection(('127.0.0.1', {port})):\n"
        "    pass\n"
        "time.sleep(30)\n"
    )
    binary, _ = _fake_codex(tmp_path, then=script)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.SIGNIN)
    try:
        result = await run_plugin(
            order,
            found=found,
            storage=storage,
            secret=SIGNED_IN,
            work=tmp_path / "work",
            binary=binary,
            launcher=launcher,
            traces=store,
        )
    finally:
        server.close()
        await server.wait_closed()
    assert result.exit_code == -1
    reader = LiveRelayReader(store, prefix=plugin_live_prefix(order.analysis_id))
    steps, _ = await reader.steps("default", after_sequence=0, after_step=0)
    assert any("before kill" in s["message"] for s in steps)


async def test_role_manifest_traces_join_kept_traces_masked(tmp_path: Path) -> None:
    """Extra globs on `[[roles]] traces` are uploaded masked beside CLI traces."""
    from dataclasses import replace

    from ge_core.run_plugins import RoleSpec

    api_key = "sk-role-trace-9999"
    store = LocalNamedObjectStore(tmp_path / "bucket")
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    role_manifest = found.manifest.model_copy(
        update={
            "roles": (
                RoleSpec(
                    name="default",
                    traces=(".alert-triage/push.log", "repo/.review/*.json"),
                ),
            )
        }
    )
    found_with_traces = replace(found, manifest=role_manifest)
    script = (
        "(home / '.alert-triage').mkdir()\n"
        f"(home / '.alert-triage/push.log').write_text('gate failed {api_key}\\n')\n"
        "(home / 'repo/.review').mkdir(parents=True)\n"
        "(home / 'repo/.review/abc123.json').write_text('{\"status\":\"complete\"}')\n"
    )
    binary, _ = _fake_codex(tmp_path, then=script)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.API_KEY).model_copy(
        update={"gateway_base_url": "https://gateway.example"}
    )
    result = await run_plugin(
        order,
        found=found_with_traces,
        storage=storage,
        secret=api_key,
        work=tmp_path / "work",
        binary=binary,
        launcher=launcher,
        traces=store,
    )
    assert result.exit_code == 0
    kept = _kept(tmp_path / "bucket")
    assert "home/.alert-triage/push.log" in kept
    assert api_key not in kept["home/.alert-triage/push.log"]
    assert kept["home/repo/.review/abc123.json"] == '{"status":"complete"}'


async def test_live_relay_masks_a_sign_in_rotated_mid_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Initial and rotated sign-in tokens are both masked in live batches."""
    from ge_core.live import vm
    from ge_core.live_relay import LiveRelayReader, plugin_live_prefix

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0.05)
    store = _CreateOnlyBucket(tmp_path / "bucket")
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    initial_event = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "id": "i0",
                "type": "agent_message",
                "text": "initial at-old and rt-old",
            },
        }
    )
    mid_auth = json.dumps(
        {
            "tokens": {
                "refresh_token": "rt-mid",
                "access_token": "at-mid",
                "account_id": "a1",
            }
        }
    )
    mid_event = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "id": "i1",
                "type": "agent_message",
                "text": "middle at-mid and rt-mid",
            },
        }
    )
    rotated_event = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "id": "i2",
                "type": "agent_message",
                "text": "rotated at-new rt-new and old at-mid rt-mid",
            },
        }
    )
    rot1 = tmp_path / "rot1"
    rot2 = tmp_path / "rot2"
    script = (
        "import time\n"
        f"print({initial_event!r}, flush=True)\n"
        f"while not Path({str(rot1)!r}).exists():\n"
        "    time.sleep(0.02)\n"
        f"auth.write_text({mid_auth!r})\n"
        f"print({mid_event!r}, flush=True)\n"
        f"while not Path({str(rot2)!r}).exists():\n"
        "    time.sleep(0.02)\n"
        f"auth.write_text({REFRESHED!r})\n"
        f"print({rotated_event!r}, flush=True)\n"
    )
    binary, _ = _fake_codex(tmp_path, rotate=False, then=script)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.SIGNIN)
    reader = LiveRelayReader(store, prefix=plugin_live_prefix(order.analysis_id))
    task = asyncio.create_task(
        run_plugin(
            order,
            found=found,
            storage=storage,
            secret=SIGNED_IN,
            work=tmp_path / "work",
            binary=binary,
            launcher=launcher,
            traces=store,
        )
    )
    try:
        for marker, gate in (("initial", rot1), ("middle", rot2)):
            for _ in range(100):
                steps, _ = await reader.steps("default", after_sequence=0, after_step=0)
                if marker in json.dumps(steps):
                    break
                await asyncio.sleep(0.05)
            gate.touch()
        result = await task
    finally:
        rot1.touch()
        rot2.touch()
        if not task.done():
            await task
    assert result.exit_code == 0
    steps, _ = await reader.steps("default", after_sequence=0, after_step=0)
    joined = json.dumps(steps)
    assert "initial" in joined and "middle" in joined and "rotated" in joined
    for token in ("at-old", "rt-old", "at-mid", "rt-mid", "at-new", "rt-new"):
        assert token not in joined


async def test_live_scrub_notices_same_size_sign_in_rewrite_with_frozen_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live scrub notices a same-size in-place sign-in rewrite with frozen lstat."""
    from ge_core import plugin_exec
    from ge_core.live.plugin_role import RoleLiveConfig

    storage = LocalFileStorage(tmp_path / "cas")
    store = _CreateOnlyBucket(tmp_path / "bucket")
    found, skill = await _staged(storage)
    order = _order(skill, CredentialKind.SIGNIN)
    checked = False
    real_lstat = Path.lstat

    async def fake_run_role_process(
        launch: list[str],
        *,
        stdout_path: Path,
        stderr_path: Path,
        timeout: float,
        stop: Callable[[asyncio.subprocess.Process], Awaitable[None]],
        live: RoleLiveConfig | None,
    ) -> tuple[int, bool]:
        """Exercise `_current_material` and `_live_scrub` with frozen lstat."""
        nonlocal checked
        assert live is not None
        home = Path(launch[launch.index("--workdir") + 1])
        auth = home / ".codex/auth.json"
        assert len(REFRESHED.encode("utf-8")) == len(SIGNED_IN.encode("utf-8"))
        frozen_stat = real_lstat(auth)

        def frozen_lstat(self: Path) -> os.stat_result:
            """Return unchanged stat identity for the sign-in file."""
            return frozen_stat if self == auth else real_lstat(self)

        monkeypatch.setattr(Path, "lstat", frozen_lstat)
        initial_material = live.material()
        assert "at-old" in initial_material and "rt-old" in initial_material
        initial_scrubbed = live.scrub("initial at-old and rt-old")
        assert "at-old" not in initial_scrubbed and "rt-old" not in initial_scrubbed

        with auth.open("r+b") as handle:
            handle.seek(0)
            handle.write(REFRESHED.encode("utf-8"))

        rotated_material = live.material()
        assert "at-new" in rotated_material and "rt-new" in rotated_material
        rotated_scrubbed = live.scrub("rotated at-new rt-new old at-old rt-old")
        for token in ("at-old", "rt-old", "at-new", "rt-new"):
            assert token not in rotated_scrubbed

        stdout_path.write_text("", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        checked = True
        return 1, False

    monkeypatch.setattr(plugin_exec, "run_role_process", fake_run_role_process)
    await run_plugin(
        order,
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=tmp_path / "codex",
        launcher=tmp_path / "sandbox",
        traces=store,
    )
    assert checked


async def test_live_scrub_caches_unchanged_bytes_and_preserves_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content cache skips unchanged bytes and keeps missing/link/size refusals."""
    from ge_core import plugin_exec
    from ge_core.cli_listing import MAX_SIGNIN_BYTES, ListingRow
    from ge_core.live.plugin_role import RoleLiveConfig

    storage = LocalFileStorage(tmp_path / "cas")
    store = _CreateOnlyBucket(tmp_path / "bucket")
    found, skill = await _staged(storage)
    order = _order(skill, CredentialKind.SIGNIN)
    checked = False
    real_rotation_of_bytes = plugin_exec.rotation_of_bytes
    rotation_calls: list[bytes] = []

    def spy_rotation_of_bytes(row: ListingRow, seeded: str, raw: bytes) -> str | None:
        """Count every `rotation_of_bytes` invocation made by `_current_material`."""
        rotation_calls.append(raw)
        return real_rotation_of_bytes(row, seeded, raw)

    monkeypatch.setattr(plugin_exec, "rotation_of_bytes", spy_rotation_of_bytes)

    async def fake_run_role_process(
        launch: list[str],
        *,
        stdout_path: Path,
        stderr_path: Path,
        timeout: float,
        stop: Callable[[asyncio.subprocess.Process], Awaitable[None]],
        live: RoleLiveConfig | None,
    ) -> tuple[int, bool]:
        """Verify cache hits and preserved refusal paths in `_current_material`."""
        nonlocal checked
        assert live is not None
        home = Path(launch[launch.index("--workdir") + 1])
        auth = home / ".codex/auth.json"

        # Unchanged initial bytes derive once across repeated chunks.
        assert live.material() == ("rt-old", "at-old")
        assert live.material() == ("rt-old", "at-old")
        assert len(rotation_calls) == 1

        # Distinct rotated bytes derive once, then cache-hit.
        auth.write_text(REFRESHED, encoding="utf-8")
        material = live.material()
        assert material == ("rt-old", "at-old", "rt-new", "at-new")
        assert live.material() == material
        assert len(rotation_calls) == 2

        # Missing file retains accumulated tokens without re-deriving.
        auth.unlink()
        assert live.material() == material
        assert len(rotation_calls) == 2

        # Symlink outside HOME is refused without reading target.
        outside = tmp_path / "outside-auth.json"
        outside.write_text(
            json.dumps(
                {
                    "tokens": {
                        "refresh_token": "rt-lnk",
                        "access_token": "at-lnk",
                        "account_id": "a1",
                    }
                }
            ),
            encoding="utf-8",
        )
        auth.symlink_to(outside)
        assert live.material() == material
        assert "rt-lnk" not in material and "at-lnk" not in material
        assert len(rotation_calls) == 2
        auth.unlink()

        # Oversized file (> MAX_SIGNIN_BYTES) is refused without re-deriving.
        oversized = json.dumps(
            {
                "tokens": {
                    "refresh_token": "rt-big",
                    "access_token": "at-big",
                    "account_id": "a1",
                },
                "pad": "x" * MAX_SIGNIN_BYTES,
            }
        )
        assert len(oversized.encode("utf-8")) > MAX_SIGNIN_BYTES
        auth.write_text(oversized, encoding="utf-8")
        assert live.material() == material
        assert "rt-big" not in material and "at-big" not in material
        assert len(rotation_calls) == 2

        # Non-UTF-8 bytes return accumulated material and cache-hit on repeat.
        auth.write_bytes(b"\xff\xfeinvalid")
        assert live.material() == material
        assert live.material() == material
        assert len(rotation_calls) == 3

        # A subsequent valid rotation is still detected and masked.
        final_auth = json.dumps(
            {
                "tokens": {
                    "refresh_token": "rt-fin",
                    "access_token": "at-fin",
                    "account_id": "a1",
                }
            }
        )
        auth.write_text(final_auth, encoding="utf-8")
        final_material = live.material()
        assert "rt-fin" in final_material and "at-fin" in final_material
        assert len(rotation_calls) == 4

        stdout_path.write_text("", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        checked = True
        return 1, False

    monkeypatch.setattr(plugin_exec, "run_role_process", fake_run_role_process)
    await run_plugin(
        order,
        found=found,
        storage=storage,
        secret=SIGNED_IN,
        work=tmp_path / "work",
        binary=tmp_path / "codex",
        launcher=tmp_path / "sandbox",
        traces=store,
    )
    assert checked


async def test_live_relay_setup_failure_still_runs_the_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live-publication setup error falls back to direct log files safely."""
    from ge_core.live import plugin_role

    def broken_setup(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Simulate a disk/permission error when preparing live publication."""
        raise OSError("no space left")

    monkeypatch.setattr(plugin_role, "prepare_role_live", broken_setup)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    result, _, _ = await _run(tmp_path, CredentialKind.SIGNIN, traces=store)
    assert result.exit_code == 0
    assert "cli/stdout.jsonl" in _kept(tmp_path / "bucket")


async def test_pump_stream_write_error_keeps_draining_without_failing() -> None:
    """If writing a live log fails, `pump_stream` still writes raw and drains to EOF."""
    import io

    from ge_core import native_trace
    from ge_core.live.plugin_role import pump_stream
    from ge_core.plugin_exec import _StreamMaskBuffer

    reader = asyncio.StreamReader()
    reader.feed_data(b"chunk1\n")
    reader.feed_data(b"chunk2\n")
    reader.feed_eof()

    class _FailingFile:
        """A file whose write raises OSError."""

        def write(self, data: bytes) -> int:
            """Fail every write."""
            raise OSError("disk full")

        def flush(self) -> None:
            """No-op flush."""

    raw = io.BytesIO()
    changed = asyncio.Event()
    await pump_stream(
        reader,
        raw,
        _FailingFile(),  # type: ignore[arg-type]
        changed,
        lambda: (),
        lambda: _StreamMaskBuffer(native_trace.mask_text),
    )
    assert reader.at_eof()
    assert raw.getvalue() == b"chunk1\nchunk2\n"


async def test_live_relay_does_not_leak_a_credential_split_across_stderr_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credential split across stderr writes across ticks never lands unmasked."""
    from ge_core.live import vm
    from ge_core.live_relay import LiveRelayReader, plugin_live_prefix

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0.05)
    secret = "sk-split-token-9999"
    store = _CreateOnlyBucket(tmp_path / "bucket")
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    script = (
        "import time\n"
        "sys.stderr.write('prefix sk-split-'); sys.stderr.flush()\n"
        "time.sleep(0.25)\n"
        "sys.stderr.write('token-9999\\n'); sys.stderr.flush()\n"
    )
    binary, _ = _fake_codex(tmp_path, then=script)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.API_KEY).model_copy(
        update={"gateway_base_url": "https://gateway.example"}
    )
    result = await run_plugin(
        order,
        found=found,
        storage=storage,
        secret=secret,
        work=tmp_path / "work",
        binary=binary,
        launcher=launcher,
        traces=store,
    )
    assert result.exit_code == 0
    reader = LiveRelayReader(store, prefix=plugin_live_prefix(order.analysis_id))
    steps, _ = await reader.steps("default.stderr", after_sequence=0, after_step=0)
    joined = json.dumps(steps)
    assert "sk-split-" not in joined and "token-9999" not in joined
    assert "prefix [redacted:" in joined


async def test_live_relay_exits_promptly_when_a_descendant_keeps_pipes_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role whose descendant holds stdout/stderr open exits 0 and applies the drain
    deadline instead of hanging until `agent_timeout_sec`."""
    import contextlib
    import signal
    from dataclasses import replace

    from ge_core.live import plugin_role, vm

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0.05)
    monkeypatch.setattr(plugin_role, "PIPE_DRAIN_SECONDS", 0.2)
    pid_file = tmp_path / "child.pid"
    store = _CreateOnlyBucket(tmp_path / "bucket")
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    short_found = replace(
        found, manifest=found.manifest.model_copy(update={"agent_timeout_sec": 2})
    )
    script = (
        "import subprocess\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(30)']\n"
        ")\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
    )
    binary, _ = _fake_codex(tmp_path, then=script)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.SIGNIN)
    try:
        result = await asyncio.wait_for(
            run_plugin(
                order,
                found=short_found,
                storage=storage,
                secret=SIGNED_IN,
                work=tmp_path / "work",
                binary=binary,
                launcher=launcher,
                traces=store,
            ),
            timeout=5.0,
        )
        assert result.exit_code == 0
    finally:
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_live_relay_cancellation_flushes_output_and_stops_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling a live-enabled role flushes output and cleans up live scratch."""
    from ge_core.live import vm
    from ge_core.live_relay import LiveRelayReader, plugin_live_prefix

    printed = asyncio.Event()

    async def on_ready(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Signal once the fake CLI has flushed its line before cancellation."""
        printed.set()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(on_ready, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 60.0)
    store = _CreateOnlyBucket(tmp_path / "bucket")
    storage = LocalFileStorage(tmp_path / "cas")
    found, skill = await _staged(storage)
    line = json.dumps(
        {
            "type": "item.completed",
            "item": {"id": "i1", "type": "agent_message", "text": "before cancel"},
        }
    )
    script = (
        f"print({line!r}, flush=True)\n"
        "import socket, time\n"
        f"with socket.create_connection(('127.0.0.1', {port})):\n"
        "    pass\n"
        "time.sleep(30)\n"
    )
    binary, _ = _fake_codex(tmp_path, then=script)
    launcher = _fake_sandbox(tmp_path)
    order = _order(skill, CredentialKind.SIGNIN)
    work = tmp_path / "work"
    task = asyncio.create_task(
        run_plugin(
            order,
            found=found,
            storage=storage,
            secret=SIGNED_IN,
            work=work,
            binary=binary,
            launcher=launcher,
            traces=store,
        )
    )
    try:
        await asyncio.wait_for(printed.wait(), timeout=10.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        server.close()
        await server.wait_closed()
    reader = LiveRelayReader(store, prefix=plugin_live_prefix(order.analysis_id))
    steps, _ = await reader.steps("default", after_sequence=0, after_step=0)
    assert any("before cancel" in s["message"] for s in steps)
    assert not list(work.glob("ge-plugin-live-*"))


async def test_live_relay_cancel_during_timeout_stop_cleans_up_pumps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling while `stop` runs after a timeout still joins/cancels pipe pumps."""
    from ge_core import native_trace
    from ge_core.live import plugin_role, vm
    from ge_core.plugin_exec import _StreamMaskBuffer

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 60.0)
    monkeypatch.setattr(plugin_role, "PIPE_DRAIN_SECONDS", 0.2)
    stop_entered = asyncio.Event()
    pumps_seen: list[asyncio.Task[None]] = []
    real_pump = plugin_role.pump_stream

    async def tracked_pump(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Record the pump task so the test can verify it finishes before return."""
        current = asyncio.current_task()
        assert current is not None
        pumps_seen.append(current)
        await real_pump(*args, **kwargs)

    async def immediate_timeout(
        _process: asyncio.subprocess.Process, _timeout: float
    ) -> int:
        """Force the timeout cleanup path immediately."""
        raise TimeoutError

    async def slow_stop(process: asyncio.subprocess.Process) -> None:
        """Signal entry, then wait so the test cancels inside timeout cleanup."""
        stop_entered.set()
        try:
            await asyncio.sleep(30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    monkeypatch.setattr(plugin_role, "pump_stream", tracked_pump)
    monkeypatch.setattr(plugin_role, "_wait_for_exit", immediate_timeout)
    work = tmp_path / "work"
    work.mkdir()
    store = _CreateOnlyBucket(tmp_path / "bucket")
    task = asyncio.create_task(
        plugin_role.run_role_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout_path=tmp_path / "stdout.jsonl",
            stderr_path=tmp_path / "stderr.txt",
            timeout=1.0,
            stop=slow_stop,
            live=plugin_role.RoleLiveConfig(
                store=store,
                work=work,
                analysis_id=uuid4(),
                role="default",
                agent="codex",
                model="gpt-6-luna",
                material=lambda: (),
                scrub=lambda text: text,
                make_buffer=lambda: _StreamMaskBuffer(native_trace.mask_text),
            ),
        )
    )
    await asyncio.wait_for(stop_entered.wait(), timeout=10.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(pumps_seen) == 2 and all(pump.done() for pump in pumps_seen)
    assert not list(work.glob("ge-plugin-live-*"))


def test_report_prompt_and_trace_readers_refuse_fifos_and_linked_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Migrated `open_plain_file` callers skip FIFOs and linked parent directories
    without blocking or pathname re-opens."""
    from types import SimpleNamespace

    from ge_core.plugin_exec import _prompt_text, _report_files, _trace_files

    found = SimpleNamespace(
        records=lambda rel: rel in {"SUMMARY.md", "results.csv", "sections/nested.md"}
    )
    out = tmp_path / "out"
    out.mkdir()
    (out / "SUMMARY.md").write_text("clean report\n", encoding="utf-8")
    os.mkfifo(out / "results.csv")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "nested.md").write_text("leaked\n", encoding="utf-8")
    (out / "sections").symlink_to(outside)

    home = tmp_path / "home"
    logs = tmp_path / "logs"
    home.mkdir()
    logs.mkdir()
    (logs / "stdout.log").write_text("ok\n", encoding="utf-8")
    os.mkfifo(logs / "pipe.log")
    (home / "linked").symlink_to(outside)

    def forbid_path_open(self: Path, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Fail if a migrated reader opens a file by pathname."""
        raise AssertionError("migrated reader must not call Path.open")

    monkeypatch.setattr(Path, "open", forbid_path_open)
    entries = _report_files(found, out)  # type: ignore[arg-type]
    assert [entry.path for entry in entries] == ["SUMMARY.md"]
    assert _prompt_text(out, "results.csv", ()) is None
    assert _prompt_text(out, "sections/nested.md", ()) is None
    assert _prompt_text(out, "SUMMARY.md", ()) == "clean report\n"

    traces = _trace_files(home, logs, ("linked/*",))
    assert [entry.name for entry in traces] == ["cli/stdout.log"]


def test_report_files_propagates_operational_open_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operational open errors like EACCES/EMFILE fail report publication instead of
    silently omitting a recorded file."""
    import errno
    from types import SimpleNamespace

    from ge_core.plugin_exec import _report_files

    found = SimpleNamespace(records=lambda rel: rel == "SUMMARY.md")
    out = tmp_path / "out"
    out.mkdir()
    (out / "SUMMARY.md").write_text("clean report\n", encoding="utf-8")
    real_open = os.open

    def fail_emfile(path, flags, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """Simulate an operational EMFILE failure when opening the recorded report."""
        if str(path) == "SUMMARY.md" and "dir_fd" in kwargs:
            raise OSError(errno.EMFILE, "too many open files")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_emfile)
    with pytest.raises(OSError) as exc_info:
        _report_files(found, out)  # type: ignore[arg-type]
    assert exc_info.value.errno == errno.EMFILE


async def test_store_traces_uses_recorded_root_from_trace_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`store_traces` reopens each trace under the `root` `_trace_files` recorded,
    never deriving the filesystem root from the trace's display-name prefix."""
    from ge_core import plugin_exec

    home, logs = tmp_path / "home", tmp_path / "logs"
    home.mkdir()
    logs.mkdir()
    stdout = logs / "stdout.log"
    stdout.write_text("cli output\n", encoding="utf-8")
    info = stdout.lstat()
    record = plugin_exec._TraceFile(
        name="custom/stdout.log",
        root=logs,
        path=stdout,
        identity=(info.st_dev, info.st_ino),
    )
    monkeypatch.setattr(plugin_exec, "_trace_files", lambda *_: [record])
    store = LocalNamedObjectStore(tmp_path / "bucket")

    kept = await plugin_exec.store_traces(
        uuid4(), home=home, logs=logs, globs=(), material=(), store=store
    )

    assert kept == 1
    assert list(_kept(tmp_path / "bucket").values()) == ["cli output\n"]


def test_prompt_text_pins_dir_fd_across_mid_walk_parent_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_prompt_text` opens through one `dir_fd`-walked `O_NOFOLLOW | O_NONBLOCK`
    descriptor and stays anchored to the opened parent across a mid-walk swap."""
    from ge_core.plugin_exec import _prompt_text

    out = tmp_path / "out"
    sub = out / "sub"
    sub.mkdir(parents=True)
    (sub / "prompt.md").write_text("clean prompt\n", encoding="utf-8")
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / "prompt.md").write_text("leaked prompt\n", encoding="utf-8")
    moved = tmp_path / "moved-sub"
    real_open = os.open
    swapped: list[bool] = []
    leaf_flags: list[int] = []

    def swap_parent_mid_walk(path, flags, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        """Replace `sub` with a symlink after its `dir_fd` opens."""
        fd = real_open(path, flags, *args, **kwargs)
        if str(path) == "sub" and "dir_fd" in kwargs and not swapped:
            sub.rename(moved)
            sub.symlink_to(decoy)
            swapped.append(True)
        elif str(path) == "prompt.md" and "dir_fd" in kwargs:
            leaf_flags.append(flags)
        return fd

    monkeypatch.setattr(os, "open", swap_parent_mid_walk)
    assert _prompt_text(out, "sub/prompt.md", ()) == "clean prompt\n"
    assert swapped == [True]
    assert len(leaf_flags) == 1
    required = os.O_NOFOLLOW | os.O_NONBLOCK
    assert (leaf_flags[0] & required) == required


async def test_sandbox_env_sets_shared_corepack_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sandbox inherits no env, so `plugin_exec` sets `COREPACK_HOME` explicitly."""
    from ge_core.plugin_exec import SANDBOX_COREPACK_HOME, SANDBOX_PATH, sandbox_env

    monkeypatch.delenv("COREPACK_HOME", raising=False)
    row = pinned_cli("codex")
    assert row is not None
    direct = sandbox_env(row, tmp_path / "direct")
    assert direct["PATH"] == SANDBOX_PATH
    assert direct["COREPACK_HOME"] == SANDBOX_COREPACK_HOME

    _, seen, _ = await _run(tmp_path, CredentialKind.SIGNIN)
    assert seen["corepack_home"] == SANDBOX_COREPACK_HOME


def test_sandbox_env_sets_shared_uv_python_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sandbox inherits no env, so `plugin_exec` passes `UV_PYTHON_INSTALL_DIR`."""
    from ge_core.plugin_exec import (
        SANDBOX,
        SANDBOX_PATH,
        SANDBOX_UV_PYTHON_INSTALL_DIR,
        DockerSandbox,
        sandbox_env,
        sandboxed,
    )

    monkeypatch.delenv("UV_PYTHON_INSTALL_DIR", raising=False)
    row = pinned_cli("codex")
    assert row is not None
    home = tmp_path / "direct"
    direct = sandbox_env(row, home)
    assert direct["PATH"] == SANDBOX_PATH
    assert direct["UV_PYTHON_INSTALL_DIR"] == SANDBOX_UV_PYTHON_INSTALL_DIR
    expected = f"UV_PYTHON_INSTALL_DIR={SANDBOX_UV_PYTHON_INSTALL_DIR}"
    assert expected in sandboxed(["codex"], home=home, env=direct, launcher=SANDBOX)
    assert expected in sandboxed(
        ["codex"], home=home, env=direct, launcher=DockerSandbox("plugin-run:test")
    )
