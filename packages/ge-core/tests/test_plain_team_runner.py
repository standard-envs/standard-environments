"""A hosted team as one ordinary task: its secret, seats file, hosts and phases."""

import json
import random
import stat
import string
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import yaml
from google.cloud import secretmanager
from harbor.agents.factory import AgentFactory
from harbor.models.trial.config import AgentConfig
from pydantic import ValidationError

from ge_core.adapters.gcp_batch_runner import GcpBatchRefused
from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeModelRoute
from ge_core.credentials.grok_session import GROK_ISSUER
from ge_core.gcp_batch.manifest import (
    SECRET_VERSION_ENV_NAME,
    BatchPhase,
    PhaseManifest,
    SecretPayload,
    manifest_object,
)
from ge_core.gcp_batch.runner import (
    PhaseSetupError,
    _build_spec,
    _load_secret_from_env,
)
from ge_core.gcp_batch.testing import DIGEST, Harness
from ge_core.harbor import provider_support as support
from ge_core.models.credential import (
    AGENT_CREDENTIAL_FILES,
    CredentialKind,
    CredentialMaterial,
    CredentialProvider,
    env_for,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.runner import JobSpec, TeamRolePayload
from ge_core.runner_code import CodeWheel, RunnerCode

JOB = UUID(int=7)
BASE64 = string.ascii_letters + string.digits + "-_"
PROXY_URL = f"https://api.example.org/api/cli-proxy/{UUID(int=9)}"
GATEWAY_URL = "https://gateway.example.org"
KEY, LOGIN = CredentialKind.API_KEY, CredentialKind.OAUTH_SUBSCRIPTION
PROXY = CredentialKind.API_PROXY
ANTHROPIC, OPENAI = CredentialProvider.ANTHROPIC, CredentialProvider.OPENAI


def _login(name: str) -> str:
    """A sign-in file's shape, which Grok's own check reads."""
    entry = {"key": name, "oidc_client_id": "made-up", "oidc_issuer": GROK_ISSUER}
    return json.dumps({"made-up": entry})


def _entry(
    harness: str, provider: CredentialProvider, kind: CredentialKind, model: str
) -> dict[str, Any]:
    """The secret's entry for one agent, built as the worker builds it."""
    route = support.team_cli_route(harness, provider, kind)
    if route.mode == "byok":
        run = support.team_seat_run(route, model, upstream=GATEWAY_URL)
        runtime = GatewayRuntime(key="made-up-gateway", base_url=GATEWAY_URL)
        grant: dict[str, Any] = {"gateway_runtime": runtime}
    elif route.mode == "proxy":
        run = support.team_seat_run(route, model, upstream=PROXY_URL)
        channel = support.gateway_channel_for(harness)
        grant = {
            "credential": CredentialMaterial(
                env=channel.runtime_env(key="made-up-proxy", base_url=PROXY_URL),
                source=CredentialSource.BYO_API_KEY,
                proxy_url=PROXY_URL,
                proxy_key_env=channel.api_key_env,
            )
        }
    else:
        run = support.team_seat_run(route, model)
        secret = _login(harness) if kind is LOGIN else "made-up-key"
        grant = {"credential": env_for(provider, kind, secret)}
    return {**grant, "run": run}


def _roles(seats: dict[str, Any], **roster: Any) -> TeamRolePayload:
    """A frozen roster of these agents and one script, with their entries."""
    members = [{"name": name, "cli": "codex", "role": None} for name in seats]
    members.append({"name": "clock", "cli": "script", "command": "true"})
    return TeamRolePayload.model_validate(
        {
            "schema_version": 1,
            "job_id": JOB,
            "roster": {"members": members, "can_message": None, **roster},
            "seats": seats,
        }
    )


def _seats() -> dict[str, Any]:
    """One agent on a raw key, one on the gateway and one through a CLI proxy."""
    return {
        "lead": _entry("claude-code", ANTHROPIC, KEY, "claude-opus-5-5"),
        "coder": {
            **_entry("pi", CredentialProvider.DEEPSEEK, KEY, "deepseek/deepseek-flash"),
            "picked": True,
        },
        "tester": _entry("codex", OPENAI, PROXY, "gpt-5.6-sol"),
    }


def _spec(roles: TeamRolePayload | None, **fields: Any) -> JobSpec:
    """An ordinary one-task job whose agent is the team."""
    config = {
        "tasks": [{"path": "/tasks/team"}],
        "agents": [{"name": "team-harness"}],
    }
    return JobSpec(job_id=JOB, harbor_job_config=config, team_roles=roles, **fields)


def _runner(tmp_path: Path) -> LocalHarborRunner:
    """A runner on the Docker lane, as the Batch VM starts one."""
    return LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")


def _written(runner: LocalHarborRunner, spec: JobSpec) -> tuple[Path, dict[str, Any]]:
    """The seats file named by the rendered config, once its channels are written."""
    [agent] = runner._render_config(spec)["agents"]
    job_dir = runner.job_dir(JOB)
    job_dir.mkdir(parents=True, exist_ok=True)
    runner._credential_channels(spec, job_dir)
    path = Path(agent["env"]["TEAM_SEATS_FILE"])
    return path, json.loads(path.read_text())


def test_the_config_names_one_class_and_every_agents_hosts(tmp_path: Path) -> None:
    """One entry reaches each agent's model; setup opens only its installers' hosts."""
    config = _runner(tmp_path)._render_config(_spec(_roles(_seats())))
    [agent] = config["agents"]
    assert agent["name"] == "team-harness"
    assert agent["import_path"] == "team_harness.harbor:PlainTeam"
    assert {
        "api.anthropic.com",
        "gateway.example.org",
        "api.example.org",
    } <= set(agent["extra_allowed_hosts"])
    setup = set(config["environment"]["extra_allowed_hosts"])
    assert {"downloads.claude.ai", "registry.npmjs.org"} <= setup
    # The two that serve both a CLI's installer and its sign-in; no model API.
    assert setup & set(agent["extra_allowed_hosts"]) == {"claude.ai", "chatgpt.com"}
    assert "made-up" not in yaml.safe_dump(config)


@pytest.mark.parametrize("kind", [KEY, LOGIN, PROXY])
@pytest.mark.parametrize(
    ("harness", "provider", "model", "script"),
    [
        ("codex", OPENAI, "gpt-5.6-sol", {"chatgpt.com", "releases.openai.com"}),
        ("claude-code", ANTHROPIC, "claude-opus-5-5", {"claude.ai"}),
    ],
)
def test_a_plugins_install_line_reaches_the_vendors_script(
    harness: str,
    provider: CredentialProvider,
    model: str,
    script: set[str],
    kind: CredentialKind,
    tmp_path: Path,
) -> None:
    """A team's setup opens the vendor's installer; an ordinary run's does not."""
    seat = _entry(harness, provider, kind, model)
    team = _runner(tmp_path / "team")._render_config(_spec(_roles({"a": seat})))
    assert script <= set(team["environment"]["extra_allowed_hosts"])
    name = f"{provider.value}/{model}"
    ordinary = JobSpec(
        job_id=JOB,
        harbor_job_config={"agents": [{"name": harness, "model_name": name}]},
        credential=seat["credential"],
    )
    alone = _runner(tmp_path / "alone")._render_config(ordinary)
    assert script.isdisjoint(alone["environment"]["extra_allowed_hosts"])


def test_a_jobs_own_host_list_opens_no_model_host_in_setup(tmp_path: Path) -> None:
    """Only a host that an agent's install needs stays open beside its model."""
    spec = _spec(_roles(_seats()))
    job = spec.harbor_job_config
    job["environment"] = {
        **(job.get("environment") or {}),
        "extra_allowed_hosts": ["api.anthropic.com", "example.org"],
    }
    config = _runner(tmp_path)._render_config(spec)
    agent = set(config["agents"][0]["extra_allowed_hosts"])
    setup = set(config["environment"]["extra_allowed_hosts"])
    assert {"api.anthropic.com"} <= agent
    assert {"example.org"} <= setup
    assert setup & agent == {"claude.ai", "chatgpt.com"}


def test_a_team_of_scripts_can_still_install_its_hub(tmp_path: Path) -> None:
    """The hub is installed in the task whichever agents the team has."""
    config = _runner(tmp_path)._render_config(_spec(_roles({})))
    assert {
        "astral.sh",
        "releases.astral.sh",
        "pypi.org",
        "files.pythonhosted.org",
    } <= (set(config["environment"]["extra_allowed_hosts"]))
    assert config["agents"][0]["extra_allowed_hosts"] == []


def test_the_seats_file_is_private_and_holds_each_agents_own_key(
    tmp_path: Path,
) -> None:
    """A raw key goes to its provider; a proxy or gateway agent gets the address."""
    path, data = _written(
        _runner(tmp_path), _spec(_roles(_seats(), ends_when=["lead"]))
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.parent.name == "secrets"
    assert data["team"] == {
        "members": [
            {"name": "lead", "cli": "codex"},
            {"name": "coder", "cli": "codex"},
            {"name": "tester", "cli": "codex"},
            {"name": "clock", "cli": "script", "command": "true"},
        ],
        "ends_when": ["lead"],
    }
    assert data["seats"].keys() == {"lead", "coder", "tester"}
    lead, coder, tester = (data["seats"][n] for n in ("lead", "coder", "tester"))
    assert lead["env"]["ANTHROPIC_API_KEY"] == "made-up-key"
    assert "ANTHROPIC_BASE_URL" not in lead["env"]
    assert coder["env"]["OPENAI_API_KEY"] == "made-up-gateway"
    assert coder["env"]["OPENAI_BASE_URL"].startswith(GATEWAY_URL)
    assert tester["env"]["OPENAI_API_KEY"] == "made-up-proxy"
    assert tester["env"]["OPENAI_BASE_URL"].startswith(PROXY_URL)
    assert [s["picked"] for s in (lead, coder, tester)] == [False, True, False]
    assert "{base_url}" not in path.read_text()
    assert "{key}" not in path.read_text()


def test_a_level_harbor_cannot_pass_is_logged_once_for_its_agent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The line says the level written and what ran; a passed level logs nothing."""
    route = support.team_cli_route("codex", OPENAI, LOGIN)
    login = {"credential": env_for(OPENAI, LOGIN, _login("codex"))}
    seats = {
        name: {**login, "run": support.team_seat_run(route, "sol", effort=effort)}
        for name, effort in (("refused", None), ("passed", "high"), ("silent", None))
    }
    # Pi runs the task's own command, which fills the level in; codex never does.
    seats["filled"] = _entry("pi", OPENAI, PROXY, "sol")
    seats["unread"] = seats["refused"]
    seats["only named"] = seats["refused"]
    seats["no place"] = seats["filled"]
    seats["named"] = {
        **login,
        "run": support.team_seat_run(
            support.team_cli_route("cursor-agent", CredentialProvider.CURSOR, LOGIN),
            "grok-4.7-high",
            effort="high",
        ),
    }
    levels = {"refused": "ultra", "passed": "high", "silent": None}
    sol = {"cli": "codex", "model": "sol"}
    members = [{"name": n, **sol, "reasoning": r} for n, r in levels.items()]
    level = {"model": "sol", "reasoning": "ultra", "command": "run {model} {reasoning}"}
    members += [
        {"name": "filled", "cli": "pi", **level},
        {"name": "unread", "cli": "codex", **level},
        {"name": "only named", "cli": "codex", "model": "sol-ultra"},
        {"name": "no place", "cli": "pi", "model": "sol-high", "command": "pi"},
        {"name": "named", "cli": "cursor-agent", "model": "grok-4.7-high"},
    ]
    _written(_runner(tmp_path), _spec(_roles(seats, members=members)))
    assert [r.getMessage() for r in caplog.records if "effort" in r.getMessage()] == [
        f"{name}: Harbor does not pass effort {level!r} to {cli}, so it runs at the "
        f"CLI's own default{unless}"
        for name, level, cli, unless in (
            ("refused", "ultra", "codex", ""),
            ("filled", "ultra", "pi", " unless the task's own command passes it"),
            ("unread", "ultra", "codex", ""),
            ("only named", "ultra", "codex", ""),
            ("no place", "high", "pi", ""),
        )
    ]


def test_two_logins_of_one_harness_keep_their_own_files(tmp_path: Path) -> None:
    """Both agents sign in from a file of the same name, so each has a folder."""
    first = _entry("codex", OPENAI, LOGIN, "gpt-5.6-sol")
    second = {**first, "credential": env_for(OPENAI, LOGIN, _login("second"))}
    runner = _runner(tmp_path)
    path, data = _written(runner, _spec(_roles({"a": first, "b": second})))
    files = [Path(data["seats"][n]["env"]["CODEX_AUTH_JSON_PATH"]) for n in "ab"]
    assert [f.read_text() for f in files] == [_login("codex"), _login("second")]
    assert {stat.S_IMODE(f.stat().st_mode) for f in files} == {0o600}
    assert "CODEX_AUTH_JSON" not in data["seats"]["a"]["env"]
    runner.discard_secrets(JOB)
    assert not any(f.exists() for f in [path, *files])


def _routed() -> list[tuple[str, CredentialProvider, CredentialKind]]:
    """Every pinned harness once on each way a team agent can sign in and reach its
    model, but OpenRouter's direct one, whose address an ordinary route row carries."""
    found: dict[tuple[str, str], tuple[str, CredentialProvider, CredentialKind]] = {}
    for harness in support.PINNED_HARNESS_PROVIDER_SUPPORT:
        for kind in (KEY, LOGIN, PROXY):
            for provider in CredentialProvider:
                route = support._harness_route(harness, provider, kind)
                if route is None or route.mode in ("gemini", "direct"):
                    continue
                if route.mode != "byok" or provider is CredentialProvider.DEEPSEEK:
                    found.setdefault((harness, route.mode), (harness, provider, kind))
    return list(found.values())


@pytest.mark.parametrize("harness,provider,kind", _routed())
def test_an_agents_entry_is_the_one_an_ordinary_run_gives_harbor(
    harness: str, provider: CredentialProvider, kind: CredentialKind, tmp_path: Path
) -> None:
    """Class, model, options and variables match the local runner's for one pick."""
    route = support.team_cli_route(harness, provider, kind)
    model, name = "some-model", route.catalog_provider.harbor_model_name("some-model")
    if route.mode == "byok":
        model = "deepseek/deepseek-flash"
        name = support.gateway_channel_for(harness).harbor_model(model)
    seat = _entry(harness, provider, kind, model)
    spec = JobSpec(
        job_id=JOB,
        harbor_job_config={"agents": [{"name": harness, "model_name": name}]},
        credential=seat.get("credential"),
        gateway_runtime=seat.get("gateway_runtime"),
    )
    alone = _runner(tmp_path / "alone")
    [ordinary] = alone._render_config(spec)["agents"]
    channel, _ = alone._credential_channels(spec, alone.job_dir(JOB))
    own = channel.per_agent.get(harness, {})
    env = {**channel.env, **own.get("env", {})}
    _, data = _written(_runner(tmp_path / "team"), _spec(_roles({"a": seat})))
    entry = data["seats"]["a"]
    for variables in (env, entry["env"]):
        for path in variables.keys() & {f.path_env for f in AGENT_CREDENTIAL_FILES}:
            variables[path] = Path(variables[path]).read_text()
    found = [
        AgentFactory.get_agent_class_from_config(AgentConfig(**named))
        for named in (
            {"name": entry["name"]},
            {"name": harness, "import_path": ordinary.get("import_path")},
        )
    ]
    assert found[0] is found[1]
    assert entry == {
        "picked": False,
        "name": ordinary.get("import_path") or harness,
        "model_name": ordinary["model_name"],
        "kwargs": {**(ordinary.get("kwargs") or {}), **channel.kwargs},
        "env": env,
    }


def test_an_agent_without_its_harbor_entry_is_not_a_plain_team() -> None:
    """Without one the class could not start the agent."""
    seat = _entry("claude-code", ANTHROPIC, KEY, "claude-opus-5-5")
    del seat["run"]
    with pytest.raises(ValidationError, match="agent entry"):
        _roles({"lead": seat})


@pytest.mark.parametrize("change", ["both", "neither", "stranger"])
def test_the_secret_names_one_roster_and_only_its_agents(change: str) -> None:
    """The operator's digest and the plain roster never travel together."""
    data = _roles(_seats()).model_dump()
    if change == "both":
        data["contract_digest"] = DIGEST
    elif change == "neither":
        del data["roster"]
    else:
        data["roster"]["members"].pop(0)
    with pytest.raises(ValidationError):
        TeamRolePayload.model_validate(data)


def _batch(tmp_path: Path, *wheels: str) -> Harness:
    """The Batch lane whose release carries these wheels beside ge-core."""
    h = Harness(tmp_path)
    extra = tuple(CodeWheel(n, "sha256:" + "c" * 64, h.wheel.path) for n in wheels)
    h.runner._code = RunnerCode(lambda: (h.wheel, *extra))
    return h


def _batch_spec(h: Harness, **kwargs: object) -> JobSpec:
    """A team launched on the Batch lane as any task is."""
    spec = h.spec(JOB, **kwargs)
    spec.harbor_job_config["agents"] = [{"name": "team-harness"}]
    return spec.model_copy(update={"credential": None, "team_roles": _roles(_seats())})


TEAM_WHEEL = "team_harness-0.4.0-py3-none-any.whl"


def _read_on_the_vm(stored: bytes, monkeypatch: pytest.MonkeyPatch) -> SecretPayload:
    """The payload a machine loads from these bytes in Secret Manager."""
    version = SimpleNamespace(payload=SimpleNamespace(data=stored))
    client = SimpleNamespace(
        access_secret_version=lambda name: version,
        transport=SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(secretmanager, "SecretManagerServiceClient", lambda: client)
    payload = _load_secret_from_env({SECRET_VERSION_ENV_NAME: "versions/1"})
    assert payload is not None
    return payload


async def test_eleven_logins_fit_one_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Secret Manager takes 65,536 bytes. A sign-in goes once per agent, compressed,
    and the judge keeps both of the forms its own task may read."""
    draw = random.Random(0)
    texts = [_login("".join(draw.choices(BASE64, k=4900))) for _ in range(12)]
    entry = _entry("codex", OPENAI, LOGIN, "gpt-5.6-sol")
    logins = [env_for(OPENAI, LOGIN, text) for text in texts]
    seats = {f"a{n}": {**entry, "credential": logins[n]} for n in range(11)}
    h = _batch(tmp_path, TEAM_WHEEL)
    changes = {"team_roles": _roles(seats), "judge_credential": logins[11]}
    await h.runner.submit(_batch_spec(h).model_copy(update=changes))
    [stored] = h.secrets.payloads.values()
    assert len(stored) <= 65_536
    secret = _read_on_the_vm(stored, monkeypatch)
    assert secret.team_roles is not None and secret.judge_credential is not None
    held = [secret.team_roles.seats[f"a{n}"].credential for n in range(11)]
    assert [c.env for c in held if c] == [{"CODEX_AUTH_JSON": t} for t in texts[:11]]
    assert secret.judge_credential.env == logins[11].env


async def test_forty_agents_on_twelve_logins_fit_one_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login many agents share goes in once, however far apart its agents are."""
    draw = random.Random(0)
    texts = [_login("".join(draw.choices(BASE64, k=4900))) for _ in range(12)]
    entry = _entry("codex", OPENAI, LOGIN, "gpt-5.6-sol")
    logins = [env_for(OPENAI, LOGIN, text) for text in texts]
    seats = {f"a{n}": {**entry, "credential": logins[n % 12]} for n in range(40)}
    h = _batch(tmp_path, TEAM_WHEEL)
    changes = {"team_roles": _roles(seats)}
    await h.runner.submit(_batch_spec(h).model_copy(update=changes))
    [stored] = h.secrets.payloads.values()
    assert len(stored) <= 65_536
    roles = _read_on_the_vm(stored, monkeypatch).team_roles
    assert roles is not None
    held = [roles.seats[f"a{n}"].credential for n in range(40)]
    assert [c.env["CODEX_AUTH_JSON"] for c in held if c] == [
        texts[n % 12] for n in range(40)
    ]


def test_a_machine_still_reads_a_secret_packed_the_old_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A team's secret stored before 2026-12-24 was packed by zlib."""
    secret = SecretPayload(team_roles=_roles(_seats()))
    old = zlib.compress(secret.model_dump_json().encode(), 9)
    assert _read_on_the_vm(old, monkeypatch) == secret


async def test_an_ordinary_secret_is_stored_as_it_was(tmp_path: Path) -> None:
    """Only a team's secret is compressed, and an agent's sign-in keeps its copies."""
    h = Harness(tmp_path)
    login = env_for(OPENAI, LOGIN, _login("alone"))
    await h.runner.submit(h.spec(JOB).model_copy(update={"credential": login}))
    [stored] = h.secrets.payloads.values()
    assert json.loads(stored)["credential"]["env"] == login.env


async def test_batch_grades_a_team_on_a_second_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both phases are ordinary, and only the first one's job holds the agents."""
    h = _batch(tmp_path, TEAM_WHEEL)
    await h.runner.submit(_batch_spec(h))
    [stored_secret] = h.secrets.payloads.values()
    secret = _read_on_the_vm(stored_secret, monkeypatch)
    assert secret.team_roles == _roles(_seats())
    held = {}
    for phase in BatchPhase:
        stored = await h.named.read(manifest_object(JOB, phase))
        assert b"made-up" not in stored
        manifest = PhaseManifest.model_validate_json(stored)
        assert manifest.schema_version == 1
        assert manifest.team_execution is None
        held[phase] = _build_spec(manifest, manifest.harbor_job_config, secret)
    assert held[BatchPhase.AGENT].team_roles == secret.team_roles
    assert held[BatchPhase.GRADER].team_roles is None


async def test_batch_takes_a_team_task_with_steps(tmp_path: Path) -> None:
    """Such a task is graded on its one machine, which holds agents and judge."""
    h = _batch(tmp_path, TEAM_WHEEL)
    await h.runner.submit(_batch_spec(h, graded_in_place=True))
    assert json.loads(h.handles.rows[JOB])["graded_in_place"]
    stored = await h.named.read(manifest_object(JOB, BatchPhase.AGENT))
    manifest = PhaseManifest.model_validate_json(stored)
    secret = SecretPayload(team_roles=_roles(_seats()))
    spec = _build_spec(manifest, manifest.harbor_job_config, secret)
    assert spec.plain_team == secret.team_roles
    assert not await h.named.exists(manifest_object(JOB, BatchPhase.GRADER))


async def test_batch_gives_a_team_the_gpu_shape_of_an_ordinary_run(
    tmp_path: Path,
) -> None:
    """The agents share the task's one container, so its GPU is theirs."""
    gpus = {"agent": {"count": 1, "types": ["T4", "L4"]}}
    h = _batch(tmp_path / "team", TEAM_WHEEL)
    alone = Harness(tmp_path / "alone")
    await h.runner.submit(_batch_spec(h, gpus=gpus))
    await alone.runner.submit(alone.spec(JOB, gpus=gpus))
    team, ordinary = [json.loads(x.handles.rows[JOB])["gpu_shapes"] for x in (h, alone)]
    assert ordinary and team == ordinary


async def test_batch_takes_a_team_only_with_its_wheel(tmp_path: Path) -> None:
    """The release that carries team-harness is what turns teams on."""
    h = _batch(tmp_path)
    with pytest.raises(GcpBatchRefused, match="hosted team execution is not enabled"):
        await h.runner.submit(_batch_spec(h))
    assert not h.secrets.payloads


def test_a_secret_for_another_job_is_refused() -> None:
    """The agents' keys belong to the attempt they were resolved for."""
    manifest = {
        "job_id": UUID(int=8),
        "phase": "agent",
        "harbor_job_config": {"agents": [{"name": "team-harness"}]},
        "task_archive_digests": [],
        "task_cas": {"bucket": "proj-cas", "project": "proj"},
    }
    with pytest.raises(PhaseSetupError, match="do not match the phase"):
        _build_spec(
            PhaseManifest.model_validate(manifest),
            {},
            SecretPayload(team_roles=_roles(_seats())),
        )


async def test_an_operators_team_still_needs_its_operator(tmp_path: Path) -> None:
    """A secret with a contract digest is the other path, refused as before."""
    data = _roles(_seats()).model_dump()
    del data["roster"]
    roles = TeamRolePayload.model_validate({**data, "contract_digest": DIGEST})
    with pytest.raises(UnsafeModelRoute, match="requires an operator"):
        await _runner(tmp_path).submit(_spec(roles))


def test_plain_team_strips_labels_from_team_seats_file(tmp_path: Path) -> None:
    """Strip member labels from `TEAM_SEATS_FILE` for `team-harness` compatibility."""
    roles = _roles(_seats())
    assert roles.roster is not None
    labeled_members = [
        {**member, "labels": {"rung": "HIGH"}} for member in roles.roster["members"]
    ]
    labeled_roles = roles.model_copy(
        update={"roster": {**roles.roster, "members": labeled_members}}
    )
    _, payload = _written(_runner(tmp_path), _spec(labeled_roles))
    assert payload["team"]["members"]
    assert all("labels" not in member for member in payload["team"]["members"])
