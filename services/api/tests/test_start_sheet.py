"""STA-1574: the start sheet says what will start and what is missing, per task shape.

The five tasks are made-up.
"""

from __future__ import annotations

import asyncio
import io
import logging
import tarfile
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, HTTPException, Request

from ge_api import deps
from ge_api.db.tables import Task
from ge_api.routers import bundles
from ge_api.services import start_sheet
from ge_api.services.owner_trust import TASK_SECRET_REFUSAL
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

PINNED = "python:3.13-slim@sha256:" + "a" * 64
NODE = "node:24-slim@sha256:" + "b" * 64
LEGACY = "gcpbatch source image approval: "

CANARY = "# made-up task\n"

TEAM = """\
schema_version = "1.4"
artifacts = ["/tmp/out.tar.gz"]
[task]
name = "acme/team"
[[verifier.collect]]
command = "python3 /opt/collect.py"
service = "main"
[verifier]
environment_mode = "separate"
[verifier.env]
REWARDKIT_JUDGE = "${{REWARDKIT_JUDGE:-}}"
[verifier.environment]
cpus = 1
[agent]
timeout_sec = 1800.0
[environment]
cpus = 2
memory_mb = 4096
[environment.env]
CLAUDE_PLUGIN_ROOT = "/opt/plugin"
[metadata.team]
ends_when = ["lead"]
[[metadata.team.members]]
name = "lead"
cli = "claude"
start = "now"
prompt = "PRIVATE-PROMPT"
command = "PRIVATE-COMMAND --model {{model}}"
[[metadata.team.members]]
name = "seat1"
cli = "codex"
start = "on_message"
[[metadata.team.members]]
name = "seat2"
cli = "agy"
start = "on_message"
[metadata.ge]
image_policy = "on_demand"
[metadata.ge.build_network]
mode = "allowlist"
allowed_hosts = ["pypi.org"]
[metadata.ge.source_images]
{approvals}
"""


def _approval(reference: str) -> str:
    """One approval row for a pinned reference."""
    name, _, digest = reference.partition("@")
    return f'"{reference}" = "docker.io/library/{name.split(":")[0]}@{digest}"'


def _write(root, files: dict[str, str]):
    """Write *files* under *root*."""
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return root


def _team(root, *, grader: str, approvals: tuple[str, ...], extra: str = ""):
    """A team task whose launcher does the work its container does not."""
    toml = TEAM.format(approvals="\n".join(map(_approval, approvals)))
    return _write(
        root,
        {
            "task.toml": toml + extra,
            "team/launcher/start.sh": "#!/bin/sh\n",
            "environment/Dockerfile": f"FROM {PINNED}\n",
            "tests/Dockerfile": f"FROM {grader}\n",
        },
    )


def _local_grader(root):
    """A grader built on a local image, with approvals for images it does not use."""
    return _team(root, grader="grader-env:0.4.8", approvals=(PINNED, NODE))


def _pinned_grader(root):
    """A grader built on approved pinned images."""
    return _team(root, grader=NODE, approvals=(PINNED, NODE))


def _services(root):
    """An agent beside live services and a collector the grader reads from."""
    toml = """\
schema_version = "1.4"
artifacts = [{ source = "/logs/reward.json", service = "collector" }]
[task]
name = "acme/services"
[verifier]
environment_mode = "separate"
[[verifier.collect]]
service = "collector"
command = "/usr/local/bin/grade"
[environment]
docker_image = "svc-env:0.1.0"
cpus = 2
memory_mb = 4096
[environment.healthcheck]
command = "/usr/local/bin/stage"
"""
    compose = """\
services:
  main:
    image: svc-env:0.1.0
  api:
    image: svc-api:0.1.0
    healthcheck: {test: [CMD, "true"]}
  store:
    image: svc-store:4.0
    healthcheck: {test: [CMD, "true"]}
  collector:
    build: {context: "${CONTEXT_DIR}/collector", dockerfile: Dockerfile}
"""
    return _write(
        root,
        {
            "task.toml": toml,
            "environment/docker-compose.yaml": compose,
            "environment/collector/Dockerfile": "FROM python:3.13-slim\n",
            "tests/Dockerfile": "FROM svc-env:0.1.0\n",
        },
    )


def _keyed(root):
    """One prebuilt container with a start-up step and keys that may stay blank."""
    toml = """\
schema_version = "1.3"
artifacts = ["/logs/trajectory.json"]
[task]
name = "acme/keyed"
[verifier]
environment_mode = "separate"
[verifier.environment.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"
[environment]
docker_image = "keyed-env:0.2.0"
cpus = 2
memory_mb = 8192
[environment.healthcheck]
command = "/usr/local/bin/stage"
[environment.env]
WORLD = "w1"
FIREWORKS_API_KEY = "${FIREWORKS_API_KEY:-}"
XAI_API_KEY = "${XAI_API_KEY:-}"
XAI_API_BASE = "${XAI_API_BASE:-}"
"""
    return _write(
        root, {"task.toml": toml, "tests/Dockerfile": "FROM python:3.13-slim\n"}
    )


def _plain(root):
    """One container, nothing before the agent, no size: all of it fine."""
    toml = """\
schema_version = "1.4"
artifacts = ["/app"]
[task]
name = "acme/plain"
[verifier]
environment_mode = "separate"
[environment]
docker_image = "plain-env:0.1.0"
"""
    return _write(
        root, {"task.toml": toml, "tests/Dockerfile": "FROM plain-env:0.1.0\n"}
    )


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    """Stand in for the two catalog reads: every image published, no key saved."""
    saved: dict[str, list[object]] = {}
    unpublished: set[str] = set()
    credential_reads: list[str] = []

    async def image_map(_session, references, **_):
        """Map each reference unless the test calls it unpublished."""
        missing = [ref for ref in references if ref in unpublished]
        return {ref: ref for ref in references if ref not in unpublished}, missing

    async def credentials(_session, *, user_id, **_):
        """The reader's own saved credentials."""
        credential_reads.append(user_id)
        return saved.get(user_id, [])

    monkeypatch.setattr(start_sheet, "registry_image_map", image_map)
    monkeypatch.setattr(start_sheet, "list_credentials", credentials)
    return SimpleNamespace(
        saved=saved, unpublished=unpublished, credential_reads=credential_reads
    )


async def _sheet(root, user_id: str = "author"):
    """The sheet of the task at *root*."""
    return await start_sheet.start_sheet(object(), user_id, root)


def _under(lines, heading: str) -> list:
    """The lines under one heading."""
    return [line for line in lines if line.heading == heading]


def _fixes(lines) -> list[tuple[str, str]]:
    """Each line that says something is missing."""
    return [(line.heading, line.fix) for line in lines if line.fix]


async def test_a_launcher_team_task_names_what_the_site_will_not_do(tmp_path) -> None:
    """A launcher, no start-up step and launch's own image refusal, each with a fix."""
    lines = await _sheet(_local_grader(tmp_path))

    (launcher,) = _under(lines, "Launcher")
    assert launcher.text.startswith("A launch runs this version's own `start.sh`")
    assert launcher.fix is None
    (before,) = _under(lines, "Before the agents")
    assert before.text == "No start-up step is set ([environment.healthcheck])."
    assert before.fix is None
    (refusal,) = [line for line in _under(lines, "Images") if line.fix]
    assert refusal.text.startswith(LEGACY) and "grader-env:0.4.8" in refusal.text
    assert "by digest" in refusal.fix and "grader-env:0.4.8" in refusal.fix
    assert "Remove the rows" in refusal.fix and NODE in refusal.fix
    (container,) = _under(lines, "Containers")
    assert container.text == (
        "main: built from environment/Dockerfile; 2 CPUs, 4096 MB; no health check."
    )
    assert container.fix is None


async def test_a_team_task_lists_who_starts_and_never_a_prompt(tmp_path) -> None:
    """Agents, how they start and what ends the run, with no prompt or command."""
    lines = await _sheet(_pinned_grader(tmp_path))

    (agents,) = _under(lines, "Agents")
    assert agents.text == (
        "3 agents. Start now: lead. Start on their first message: seat1, seat2. "
        "ends_when: lead. They are stopped after 1800 s ([agent].timeout_sec)."
    )
    assert not [line for line in _under(lines, "Images") if line.fix]
    assert not any("PRIVATE-" in f"{line.text}{line.fix}" for line in lines)
    (grader,) = _under(lines, "Files for the grader")
    assert grader.text == (
        "A separate grader is handed: /tmp/out.tar.gz; "
        "what `python3 /opt/collect.py` collects in main."
    )
    (keys,) = _under(lines, "Keys")
    assert keys.text.startswith("Set by the run") and "REWARDKIT_JUDGE" in keys.text


async def test_a_team_field_launch_refuses_is_said_in_its_words(tmp_path) -> None:
    """A field the hosted check does not know is named as launch names it."""
    toml = _pinned_grader(tmp_path) / "task.toml"
    toml.write_text(toml.read_text().replace('start = "now"', 'mystery = "tmux"'))

    (refused,) = _under(await _sheet(tmp_path), "Agents")

    assert refused.text == "a hosted team cannot use members.0.mystery"
    assert refused.fix


async def test_services_without_a_size_or_a_health_check_are_named(tmp_path) -> None:
    """Each sidecar the machine is not sized for, and the one nothing waits for."""
    lines = await _sheet(_services(tmp_path))

    containers = {
        line.text.partition(":")[0]: line for line in _under(lines, "Containers")
    }
    assert containers["main"].fix is None
    assert all("`cpus`" in containers[n].fix for n in ("api", "store", "collector"))
    assert "healthcheck" in containers["collector"].fix
    assert "healthcheck" not in containers["api"].fix
    (before,) = _under(lines, "Before the agents")
    assert before.text == "`/usr/local/bin/stage` must pass first."
    images = " ".join(line.text for line in _under(lines, "Images"))
    assert "No digest" in images and "svc-store:4.0" in images
    (grader,) = _under(lines, "Files for the grader")
    assert "/logs/reward.json from collector" in grader.text and grader.fix is None


async def test_a_switched_off_check_and_an_empty_service_are_said_plainly(
    tmp_path,
) -> None:
    """No agent starting at once, and a service that names nothing to run."""
    toml = _pinned_grader(tmp_path / "team") / "task.toml"
    toml.write_text(toml.read_text().replace('start = "now"', 'start = "on_message"'))
    (agents,) = _under(await _sheet(tmp_path / "team"), "Agents")
    assert agents.text.startswith("3 agents. Start on their first message: lead,")

    path = _services(tmp_path / "svc") / "environment/docker-compose.yaml"
    path.write_text(
        path.read_text().replace(
            "  main:\n", "  main:\n    healthcheck: {disable: true}\n"
        )
        + "  idle: {}\n"
    )
    toml = tmp_path / "svc" / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            '[environment.healthcheck]\ncommand = "/usr/local/bin/stage"\n', ""
        )
    )
    containers = [
        line.text for line in _under(await _sheet(tmp_path / "svc"), "Containers")
    ]
    assert containers[0].endswith("no health check.")
    assert (
        containers[-1] == "idle: no image and no build; no size set; no health check."
    )


async def test_keys_that_may_stay_blank_are_optional(tmp_path) -> None:
    """A key with a default is optional, a setting is no key, and nothing is missing."""
    lines = await _sheet(_keyed(tmp_path))

    optional = [
        line for line in _under(lines, "Keys") if line.text.startswith("Optional")
    ]
    assert "FIREWORKS_API_KEY, XAI_API_KEY" in optional[0].text
    assert "XAI_API_BASE" not in optional[0].text
    assert _fixes(lines) == []


async def test_a_plain_task_is_asked_for_nothing(tmp_path) -> None:
    """One container, no start-up step and no size are fine for an ordinary task."""
    lines = await _sheet(_plain(tmp_path))

    assert [line.heading for line in lines][:2] == ["Containers", "Before the agents"]
    assert _fixes(lines) == []
    assert not _under(lines, "Launcher")
    (container,) = _under(lines, "Containers")
    assert (
        container.text == "main: image plain-env:0.1.0; no size set; no health check."
    )


async def test_an_image_with_no_published_copy_is_named_as_launch_does(
    tmp_path, catalog
) -> None:
    """A local image nobody published is missing, in launch's own sentence."""
    catalog.unpublished.add("plain-env:0.1.0")

    (missing,) = [line for line in await _sheet(_plain(tmp_path)) if line.fix]

    assert missing.text == (
        "image 'plain-env:0.1.0' is local-only with no pushed registry digest; "
        "a Batch VM cannot pull it"
    )


async def test_a_separate_grader_given_no_file_is_named(tmp_path) -> None:
    """A separate grader with no artifacts and no collect hook would see nothing."""
    toml = _plain(tmp_path) / "task.toml"
    toml.write_text(toml.read_text().replace('artifacts = ["/app"]\n', ""))

    (grader,) = _under(await _sheet(tmp_path), "Files for the grader")

    assert grader.text == "No files are handed to the grader."
    assert "artifacts" in grader.fix


async def test_a_compose_service_cannot_be_given_a_key(tmp_path) -> None:
    """A service gets only the judge's login, so its own key is missing."""
    path = _services(tmp_path) / "environment/docker-compose.yaml"
    path.write_text(
        path.read_text()
        + "    environment:\n"
        + "      REVIEW_API_KEY: ${REVIEW_API_KEY}\n"
        + "      OTHER: $${NOT_A_VARIABLE_TOKEN} ${CONTEXT_DIR}\n"
    )

    (missing,) = [line for line in _under(await _sheet(tmp_path), "Keys") if line.fix]

    assert missing.text == (
        "Missing: REVIEW_API_KEY, named in environment/docker-compose.yaml."
    )
    assert "judge" in missing.fix and "[environment.env]" in missing.fix


async def test_compose_names_are_the_ones_launch_looks_up(tmp_path) -> None:
    """Each default form, a name inside another's default, and unclosed text."""
    path = _services(tmp_path) / "environment/docker-compose.yaml"
    path.write_text(
        path.read_text()
        + "    environment:\n"
        + "      A: ${A_API_KEY:-x} ${B_API_KEY-x} ${C_API_KEY:?say} $D_API_KEY\n"
        + "      E: ${E_API_KEY:-${F_API_KEY}}\n"
        + "      I: ${I_API_KEY:+set} ${J_API_KEY+set}\n"
        + f'      G: "{"${H_API_KEY-" * 600}"\n'
    )

    lines = _under(await _sheet(tmp_path), "Keys")

    assert [line.text.partition(",")[0] for line in lines if line.fix] == [
        "Missing: C_API_KEY",
        "Missing: D_API_KEY",
        "Missing: F_API_KEY",
    ]
    # Launch leaves an unclosed `${` as text, so H_API_KEY is no name here either.
    assert lines[0].text.endswith(
        ": A_API_KEY, B_API_KEY, E_API_KEY, I_API_KEY, J_API_KEY."
    )


async def test_a_task_toml_harbor_cannot_read_is_a_line_not_an_error(tmp_path) -> None:
    """The sheet refuses nothing, so an unreadable task is said, never raised."""
    _write(
        tmp_path,
        {
            "task.toml": "[environment]\ncpus = 'many'\n",
            "team/launcher/start.sh": "",
        },
    )

    lines = await _sheet(tmp_path)

    assert lines[0].text == "Harbor cannot read task.toml."
    assert "environment.cpus" in lines[0].fix
    assert [line.heading for line in lines] == ["Containers", "Launcher"]


async def test_a_launcher_is_still_read_from_a_task_toml_harbor_refuses(
    tmp_path,
) -> None:
    """A mistake elsewhere in the file does not hide that the script is what runs."""
    _write(
        tmp_path,
        {
            "task.toml": "[environment]\ncpus = 'many'\n"
            "[metadata.ge]\nlauncher = 'package'\n",
            "team/launcher/start.sh": "",
        },
    )

    (launcher,) = _under(await _sheet(tmp_path), "Launcher")

    assert launcher.text.startswith("A launch runs this version's own `start.sh`")


def _token(*, default: bool = False) -> SimpleNamespace:
    """A live saved Hugging Face token, as `list_credentials` returns its row."""
    return SimpleNamespace(
        credential_id="c1",
        provider=CredentialProvider.HUGGINGFACE,
        kind=CredentialKind.API_KEY,
        is_default=default,
        expires_at=None,
        revoked_at=None,
        created_at=datetime.now(UTC),
    )


async def test_saved_and_missing_are_the_readers_own(
    tmp_path, catalog, monkeypatch
) -> None:
    """A second user of one task sees their own credentials' state, not the author's."""
    from ge_api.routers import tasks

    toml = _plain(tmp_path / "task") / "task.toml"
    toml.write_text(toml.read_text() + '[environment.env]\nHF_TOKEN = "${HF_TOKEN}"\n')
    storage = LocalFileStorage(tmp_path / "store")
    digest = (await storage.put_dir_layered(tmp_path / "task")).digest
    catalog.saved["author"] = [_token()]

    task_id = uuid4()

    async def visible(*_):
        """Both users may read the task's files."""
        return digest

    monkeypatch.setattr(tasks, "read_visible_task_digest", visible)

    async def keys(user_id: str) -> list:
        """The Keys lines the task page gets for one reader."""
        session = _FakeTaskSession(
            [
                _task_row(
                    task_id=task_id,
                    org="acme",
                    name="plain",
                    version=1,
                    digest="sha256:" + "0" * 64,
                    contributor_id="author",
                    state=ReviewState.ACCEPTED,
                )
            ]
        )
        principal = SimpleNamespace(user_id=user_id)
        read = await tasks.get_task_start_sheet(principal, session, storage, task_id)
        return _under(read.lines, "Keys")

    (mine,) = await keys("author")
    (theirs,) = await keys("reader")

    assert mine.text == "Saved, filled from your Credentials: HF_TOKEN."
    assert mine.fix is None
    assert theirs.text == "Missing: HF_TOKEN, named in [environment.env]."
    assert theirs.fix == (
        "HF_TOKEN needs a Hugging Face token; save one in Settings > Credentials"
    )


async def _nothing() -> None:
    """A session with nothing to release."""


async def test_a_token_is_saved_only_for_a_table_launch_reads(
    tmp_path, catalog
) -> None:
    """Launch never reads the grader environment's env, so no saved token fills it."""
    toml = _plain(tmp_path) / "task.toml"
    toml.write_text(
        toml.read_text() + '[verifier.environment.env]\nHF_TOKEN = "${HF_TOKEN}"\n'
    )
    catalog.saved["author"] = [_token()]

    (key,) = _under(await _sheet(tmp_path), "Keys")

    assert key.text == "Missing: HF_TOKEN, named in [verifier.environment.env]."
    assert key.fix == (
        "The site cannot fill this name here; give it a default in task.toml."
    )


def _composed(
    root, compose: str, *, toml: str = "", files: dict[str, str] | None = None
):
    """The plain task with a Compose file, more task.toml and more files."""
    _plain(root)
    text = (root / "task.toml").read_text()
    return _write(
        root,
        {
            "task.toml": text + toml,
            "environment/docker-compose.yaml": compose,
            **(files or {}),
        },
    )


def _key_lines(lines) -> dict[str, str]:
    """Each Keys line's names, by the first words that say their state."""
    found = [line.text.rstrip(".").partition(": ") for line in _under(lines, "Keys")]
    return {state.partition(",")[0].split(" ")[0]: names for state, _, names in found}


KEYED_SERVICE = "services:\n  api:\n    image: a:1\n    command: ${HF_TOKEN}\n"


async def test_a_token_saved_for_the_grader_is_still_missing_in_compose(
    tmp_path, catalog
) -> None:
    """Launch gives a grader's saved token to the grader alone."""
    toml = '[verifier.env]\nHF_TOKEN = "${HF_TOKEN}"\n'
    catalog.saved["author"] = [_token()]

    lines = await _sheet(_composed(tmp_path, KEYED_SERVICE, toml=toml))

    assert _key_lines(lines) == {
        "Saved": "HF_TOKEN (in [verifier.env])",
        "Missing": "HF_TOKEN, named in environment/docker-compose.yaml",
    }


async def test_a_token_the_environment_names_reaches_compose_and_the_grader(
    tmp_path, catalog
) -> None:
    """A no-default `[environment.env]` name puts the token in Harbor's own process."""
    toml = (
        '[environment.env]\nHUB_LOGIN = "${HF_TOKEN}"\n'
        '[verifier.environment.env]\nHF_TOKEN = "${HF_TOKEN}"\n'
    )
    catalog.saved["author"] = [_token()]

    lines = await _sheet(_composed(tmp_path, KEYED_SERVICE, toml=toml))

    assert _key_lines(lines) == {"Saved": "HF_TOKEN"}


async def test_a_value_the_task_sets_itself_is_not_missing_in_compose(tmp_path) -> None:
    """Compose reads an `[environment.env]` key, unless it is blank and must not be."""
    compose = (
        "services:\n  api:\n    image: a:1\n    environment:\n"
        "      A: ${SET_PASSWORD}\n      B: ${BLANK_PASSWORD:?say}\n"
    )
    toml = '[environment.env]\nSET_PASSWORD = "p"\nBLANK_PASSWORD = ""\n'

    lines = await _sheet(_composed(tmp_path, compose, toml=toml))

    assert _key_lines(lines) == {
        "Missing": "BLANK_PASSWORD, named in environment/docker-compose.yaml"
    }


async def test_a_saved_value_beats_the_tasks_blank_one_in_compose(
    tmp_path, catalog
) -> None:
    """Harbor 0.32 keeps its process's value over the same `[environment.env]` key."""
    compose = (
        "services:\n  api:\n    image: a:1\n    environment:\n"
        "      A: ${HF_TOKEN:?say}\n"
    )
    toml = '[environment.env]\nHUB_LOGIN = "${HF_TOKEN}"\nHF_TOKEN = ""\n'
    catalog.saved["author"] = [_token()]

    lines = await _sheet(_composed(tmp_path, compose, toml=toml))

    assert _key_lines(lines) == {"Saved": "HF_TOKEN"}


async def test_a_judge_key_is_the_runs_only_for_the_grader_and_compose(
    tmp_path,
) -> None:
    """Launch keeps provider keys out of the process `[environment.env]` reads."""
    toml = (
        '[environment.env]\nOPENAI_API_KEY = "${OPENAI_API_KEY}"\n'
        '[verifier.env]\nOPENAI_API_KEY = "${OPENAI_API_KEY}"\n'
        'REWARDKIT_JUDGE = "${REWARDKIT_JUDGE}"\n'
    )
    compose = "services:\n  api:\n    image: a:1\n    command: ${ANTHROPIC_API_KEY}\n"

    lines = await _sheet(_composed(tmp_path, compose, toml=toml))

    assert _key_lines(lines) == {
        "Set": "ANTHROPIC_API_KEY, OPENAI_API_KEY (in [verifier.env]), REWARDKIT_JUDGE",
        "Missing": "OPENAI_API_KEY, named in [environment.env]",
    }


async def test_a_health_check_turned_off_by_none_is_off(tmp_path) -> None:
    """Docker reads `test: ["NONE"]` as no health check."""
    compose = 'services:\n  api:\n    image: a:1\n    healthcheck: {test: ["NONE"]}\n'

    lines = _under(await _sheet(_composed(tmp_path, compose)), "Containers")

    assert lines[1].text.endswith("no health check.")
    assert "Add a `healthcheck` to api" in lines[1].fix


@pytest.mark.parametrize(
    ("docker_image", "main", "runs"),
    [
        ("p:1", "image: c:1", "image c:1"),
        ("p:1", "build: {context: ., dockerfile: w.recipe}", "image p:1"),
        (
            "",
            "build: {context: '${CONTEXT_DIR}/sub', dockerfile: w.recipe}",
            "built from environment/sub/w.recipe",
        ),
        ("", "image: c:1", "built from environment/Dockerfile"),
        ("", "init: true", "built from environment/Dockerfile"),
    ],
)
async def test_main_runs_what_harbor_starts(tmp_path, docker_image, main, runs) -> None:
    """A Compose image beats `docker_image`, which beats every build."""
    recipe = f"FROM {PINNED}\n"
    _composed(
        tmp_path,
        f"services:\n  main:\n    {main}\n",
        files={
            "environment/Dockerfile": recipe,
            "environment/w.recipe": recipe,
            "environment/sub/w.recipe": recipe,
        },
    )
    toml = tmp_path / "task.toml"
    named = f'docker_image = "{docker_image}"' if docker_image else ""
    toml.write_text(toml.read_text().replace('docker_image = "plain-env:0.1.0"', named))

    container = _under(await _sheet(tmp_path), "Containers")[0]

    assert container.text.startswith(f"main: {runs};")


async def test_a_main_with_nothing_to_start_from_is_missing_it(tmp_path) -> None:
    """Harbor builds `main` without `docker_image`, a Compose image or not."""
    _composed(tmp_path, "services:\n  main:\n    image: c:1\n")
    toml = tmp_path / "task.toml"
    toml.write_text(toml.read_text().replace('docker_image = "plain-env:0.1.0"', ""))

    container = _under(await _sheet(tmp_path), "Containers")[0]

    assert "no docker_image and no environment/Dockerfile" in container.text
    assert "docker_image" in container.fix


async def test_an_on_demand_main_is_built_whatever_its_name(tmp_path) -> None:
    """On demand, `docker_image` only names what the recipe builds."""
    toml = _pinned_grader(tmp_path) / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            "[environment]\n", '[environment]\ndocker_image = "team-env:1"\n'
        )
    )

    lines = await _sheet(tmp_path)

    assert _under(lines, "Containers")[0].text.startswith(
        "main: built from environment/Dockerfile;"
    )
    assert not [line for line in _under(lines, "Images") if line.fix]


async def test_a_recipe_that_is_not_among_the_files_is_named(tmp_path) -> None:
    """A Compose build whose recipe was never sent cannot be built."""
    compose = "services:\n  api:\n    build: {context: api, dockerfile: w.recipe}\n"

    lines = _under(await _sheet(_composed(tmp_path, compose)), "Containers")

    assert lines[1].text.startswith("api: built from environment/api/w.recipe;")
    assert "environment/api/w.recipe is not among the task's files" in lines[1].fix


async def test_a_size_launch_cannot_read_is_said_on_its_service(tmp_path) -> None:
    """One bad `deploy` leaves every other line of the sheet standing."""
    compose = (
        "services:\n  api:\n    image: a:1\n    deploy: 3\n"
        "  db:\n    image: d:1\n    deploy:\n      resources:\n"
        "        limits: {cpus: '2', memory: 1g}\n"
    )

    lines = _under(await _sheet(_composed(tmp_path, compose)), "Containers")

    assert "compose deploy must be a map" in lines[1].fix
    assert lines[2].text.startswith("db: image d:1; 2 CPUs, 1g;")


@pytest.mark.parametrize(
    ("limits", "size", "fix"),
    [
        ("cpus: 4", "4 CPUs, 4096 MB", None),
        ("mem_limit: 8g", "2 CPUs, 8g", None),
        (
            "deploy: 3",
            "2 CPUs, 4096 MB",
            "Correct main's size: compose deploy must be a map.",
        ),
    ],
)
async def test_mains_size_is_the_one_compose_leaves_it(
    tmp_path, limits, size, fix
) -> None:
    """Harbor puts the task's Compose file after the sizes of task.toml."""
    _composed(tmp_path, f"services:\n  main:\n    {limits}\n")
    toml = tmp_path / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            "[environment]\n", "[environment]\ncpus = 2\nmemory_mb = 4096\n"
        )
    )

    container = _under(await _sheet(tmp_path), "Containers")[0]

    assert container.text == (f"main: image plain-env:0.1.0; {size}; no health check.")
    assert container.fix == fix


async def test_an_approved_tag_is_not_called_changeable(tmp_path) -> None:
    """Launch pins a tag to its approved digest, so a later start gets the same one."""
    toml = _pinned_grader(tmp_path) / "task.toml"
    (tmp_path / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    row = '"alpine:3.22" = "docker.io/library/alpine@sha256:' + "c" * 64 + '"'
    toml.write_text(toml.read_text().replace(_approval(PINNED), row))

    images = _under(await _sheet(tmp_path), "Images")

    assert "alpine:3.22" in images[0].text
    assert not any("No digest" in line.text or line.fix for line in images)


async def test_a_stale_row_does_not_undo_the_other_approvals(tmp_path) -> None:
    """A refused table still names the digest of each tag it approves."""
    _team(tmp_path, grader=PINNED, approvals=(PINNED, NODE))
    (tmp_path / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    toml = tmp_path / "task.toml"
    row = '"alpine:3.22" = "docker.io/library/alpine@sha256:' + "c" * 64 + '"\n'
    toml.write_text(toml.read_text() + row)

    images = _under(await _sheet(tmp_path), "Images")

    assert [line.fix for line in images if line.fix] == [
        f"Remove the rows the task does not use: {NODE}."
    ]
    assert not any("No digest" in line.text for line in images)


async def test_approvals_the_task_no_longer_uses_are_the_only_fault(tmp_path) -> None:
    """A stale `source_images` row alone stops a launch, so it is named to remove."""
    _team(tmp_path, grader=PINNED, approvals=(PINNED, NODE))

    (stale,) = [line for line in _under(await _sheet(tmp_path), "Images") if line.fix]

    assert stale.text.startswith(LEGACY)
    assert stale.fix == f"Remove the rows the task does not use: {NODE}."


async def test_a_team_table_without_members_is_one_agent(tmp_path) -> None:
    """Launch plans a team only from its members."""
    toml = _plain(tmp_path) / "task.toml"
    toml.write_text(toml.read_text() + '[metadata.team]\nname = "crew"\n')

    (agents,) = _under(await _sheet(tmp_path), "Agents")

    assert agents.text == "One agent, picked at launch."


async def test_the_time_limit_adds_up_the_steps_own(tmp_path) -> None:
    """A step's own limit replaces `[agent]`'s, and the steps run in turn."""
    toml = _plain(tmp_path) / "task.toml"
    toml.write_text(
        toml.read_text()
        + '[agent]\ntimeout_sec = 100.0\n[[steps]]\nname = "one"\n'
        + '[[steps]]\nname = "two"\n[steps.agent]\ntimeout_sec = 250.0\n'
    )

    (agents,) = _under(await _sheet(tmp_path), "Agents")

    assert "350 s" in agents.text and "100 s" not in agents.text


async def test_a_stored_sheet_waits_for_a_task_page_slot(monkeypatch) -> None:
    """The sheet shares the task page's slots, so repeated reads cannot pile up."""
    from ge_api.routers import tasks
    from ge_api.services import task_workspace

    read: list[str] = []

    async def digest(*_):
        """The caller may read the task."""
        return "sha256:0"

    async def sheet(*_, **__):
        """Note the read."""
        read.append("sheet")
        return []

    monkeypatch.setattr(tasks, "read_visible_task_digest", digest)
    monkeypatch.setattr(tasks, "stored_start_sheet", sheet)
    slots = task_workspace._projection_semaphore()
    for _ in range(task_workspace.MAX_CONCURRENT_PROJECTIONS):
        await slots.acquire()
    waiting = asyncio.create_task(
        tasks.get_task_start_sheet(
            SimpleNamespace(user_id="u"), SimpleNamespace(close=_nothing), object(), "t"
        )
    )
    for _ in range(10):
        await asyncio.sleep(0)
    assert read == []

    slots.release()
    await waiting

    assert read == ["sheet"]


MARKER = "made-up-marker-7f3a"


def _tar(files: dict[str, str]) -> bytes:
    """A `.tar.gz` of *files*, as `se` packs them."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, body in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(body.encode())
            archive.addfile(member, io.BytesIO(body.encode()))
    return buffer.getvalue()


@pytest.fixture
def api():
    """The bundle routes alone, signed in only when the test sends a user header."""
    app = FastAPI()
    app.include_router(bundles.router)

    async def principal(request: Request) -> Principal:
        """Sign in as the header's user, or refuse when it is absent."""
        if not (user := request.headers.get("x-test-user")):
            raise HTTPException(401, "Not signed in")
        role = request.headers.get("x-test-role", Role.CONTRIBUTOR)
        return Principal(user_id=user, role=Role(role))

    app.dependency_overrides[deps.get_current_user] = principal
    app.dependency_overrides[deps.get_session] = object
    # The unsent-files route stores nothing, so any use of the bucket fails here.
    app.dependency_overrides[deps.get_object_storage] = object
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def _post(api, data: bytes, user: str | None = "author", **headers: str):
    """POST *data* to the unsent-files route."""
    async with api:
        return await api.post(
            "/bundles/start-sheet",
            headers={**({"x-test-user": user} if user else {}), **headers},
            files={"bundle": ("task.tar.gz", data, "application/gzip")},
        )


async def test_unsent_files_get_the_sheet_and_leave_nothing(
    api, tmp_path, caplog
) -> None:
    """The same lines a stored copy gets, with nothing of the files in a log."""
    task = _plain(tmp_path / "task")
    (task / "environment").mkdir()
    (task / "environment/Dockerfile").write_text(f"# {MARKER}\nFROM {PINNED}\n")
    # Past 2 MiB the upload reader streams a file instead of handing over its bytes.
    (task / "environment/data.bin").write_text("0" * (3 * 1024 * 1024))
    files = {
        p.relative_to(task).as_posix(): p.read_text()
        for p in task.rglob("*")
        if p.is_file()
    }
    caplog.set_level(logging.DEBUG)

    response = await _post(api, _tar(files))

    assert response.status_code == 200, response.text
    lines = response.json()["lines"]
    storage = LocalFileStorage(tmp_path / "store")
    digest = (await storage.put_dir_layered(task)).digest
    stored = await start_sheet.stored_start_sheet(
        object(), "author", storage, digest, task_id=uuid4()
    )
    assert lines == [line.model_dump() for line in stored]
    assert lines[0]["text"].startswith("main: image plain-env:0.1.0")
    assert MARKER not in caplog.text and "plain-env" not in caplog.text


async def test_unsent_recipes_that_came_empty_are_named(api, tmp_path) -> None:
    """Compose's own parser finds the recipe, a quoted key and an odd name included."""
    compose = 'services:\n  api:\n    build: {"context": ., "dockerfile": "w.recipe"}\n'
    task = _composed(
        tmp_path,
        compose,
        files={"environment/w.recipe": "", "environment/data.txt": ""},
    )
    files = {
        p.relative_to(task).as_posix(): p.read_text()
        for p in task.rglob("*")
        if p.is_file()
    }

    response = await _post(api, _tar(files))

    assert response.json()["unread"] == ["environment/w.recipe"]


async def test_unsent_files_past_what_a_sheet_reads_are_one_line(
    api, monkeypatch
) -> None:
    """The files are held in memory, so past a view's own limit none is read."""
    monkeypatch.setattr(start_sheet, "MAX_EXPANDED_VIEW_BYTES", 100)

    response = await _post(api, _tar({"task.toml": "", "big": "0" * 101}))

    assert response.status_code == 200, response.text
    (line,) = response.json()["lines"]
    assert line["text"] == "The start sheet could not be read from these files."


@pytest.mark.parametrize(
    "data",
    [_tar({"../outside": "x", "task.toml": ""}), b"not a tarball"],
    ids=["path-out", "not-an-archive"],
)
async def test_unsent_files_are_read_as_safely_as_an_upload(api, data) -> None:
    """A path out of the task, or no archive at all, gets the upload's refusal."""
    response = await _post(api, data)

    assert response.status_code == 422, response.text


async def test_unsent_files_need_a_sign_in(api) -> None:
    """An anonymous caller is turned away before any file is read."""
    response = await _post(api, _tar({"task.toml": ""}), user=None)

    assert response.status_code == 401


async def test_unsent_files_need_the_role_an_upload_needs(api) -> None:
    """A lab member cannot upload, so cannot send files here either."""
    data = _tar({"task.toml": ""})

    response = await _post(api, data, **{"x-test-role": "lab"})

    assert response.status_code == 403


async def test_the_upload_answer_carries_the_sheet_of_what_was_sent(
    tmp_path, monkeypatch
) -> None:
    """Its own files' sheet, read only once the upload is committed."""
    storage = LocalFileStorage(tmp_path / "store")
    digest = (await storage.put_dir_layered(_plain(tmp_path / "task"))).digest

    async def task_read(*_, **__):
        """A task row, whatever it says."""

    order: list[str] = []
    read_sheet = bundles.stored_start_sheet

    async def sheet(*args, **kwargs):
        """Note when the sheet is read."""
        order.append("sheet")
        return await read_sheet(*args, **kwargs)

    async def commit() -> None:
        """Note when the upload becomes durable."""
        order.append("commit")

    monkeypatch.setattr(bundles, "stored_start_sheet", sheet)
    monkeypatch.setattr(bundles, "task_read", task_read)
    monkeypatch.setattr(bundles, "BundleIngestResponse", SimpleNamespace)
    monkeypatch.setattr(
        bundles, "ValidityGateRead", SimpleNamespace(model_validate=lambda _: None)
    )
    result = SimpleNamespace(
        task=SimpleNamespace(task_id=uuid4(), archive_digest="sha256:" + "0" * 64),
        digest="sha256:" + "1" * 64,
        archive_digest=digest,
        size_bytes=1,
        created=False,
        gate=None,
    )

    answer = await bundles.ingest_response(
        SimpleNamespace(commit=commit),
        result,
        SimpleNamespace(user_id="author"),
        storage,
    )

    assert answer.start_sheet[0].text.startswith("main: image plain-env:0.1.0")
    assert order == ["commit", "sheet"]


async def test_a_task_the_reader_cannot_see_has_no_sheet(monkeypatch) -> None:
    """Key and image names go only to those who can read the task's files."""
    from ge_api.routers import tasks
    from ge_api.services.task_tree import TaskTreeNotFound

    async def hidden(*_):
        """The visibility query found no such task for this reader."""
        raise TaskTreeNotFound("no task t1")

    monkeypatch.setattr(tasks, "read_visible_task_digest", hidden)

    with pytest.raises(HTTPException) as refused:
        await tasks.get_task_start_sheet(
            SimpleNamespace(user_id="reader"), object(), object(), "t1"
        )

    assert refused.value.status_code == 404


def _task_row(
    *,
    org: str,
    name: str,
    version: int,
    digest: str,
    contributor_id: str,
    state: ReviewState = ReviewState.DRAFT,
    visibility: TaskVisibility = TaskVisibility.PRIVATE,
    forked_from_digest: str | None = None,
    task_id: UUID | None = None,
) -> SimpleNamespace:
    """A Task-shaped row for mocked session queries without a database."""
    return SimpleNamespace(
        task_id=task_id or uuid4(),
        org=org,
        name=name,
        version=version,
        digest=digest,
        contributor_id=contributor_id,
        state=state,
        visibility=visibility,
        forked_from_digest=forked_from_digest,
    )


class _FakeTaskSession:
    """In-memory session evaluating Task reads and lineage CTEs behaviorally."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        """Store synthetic Task rows."""
        self.rows = rows
        self.closed = False

    async def close(self) -> None:
        """Match `AsyncSession.close` used by `get_task_start_sheet`."""
        self.closed = True

    async def commit(self) -> None:
        """Match `AsyncSession.commit` used by `ingest_response`."""

    async def get(self, model: object, ident: object) -> SimpleNamespace | None:
        """Return the matching Task row by primary key."""
        if model is Task:
            return next((row for row in self.rows if row.task_id == ident), None)
        return None

    async def scalar(self, stmt: Any) -> Any:
        """Evaluate `SELECT Task.forked_from_digest WHERE ... ORDER BY ... LIMIT 1`."""
        matches = list(self.rows)
        where = stmt.whereclause
        clauses = (
            list(where.clauses)
            if isinstance(where, sa.sql.elements.BooleanClauseList)
            else ([where] if where is not None else [])
        )
        for clause in clauses:
            assert isinstance(clause, sa.sql.elements.BinaryExpression), clause
            assert clause.operator is sa.sql.operators.eq, clause
            col = clause.left.key
            val = clause.right.value
            matches = [row for row in matches if getattr(row, col) == val]
        for order in stmt._order_by_clauses:
            if isinstance(order, sa.sql.elements.UnaryExpression):
                desc = order.modifier is sa.sql.operators.desc_op
                col = order.element.key
            else:
                desc = False
                col = order.key
            matches.sort(key=lambda row: getattr(row, col), reverse=desc)
        if stmt._limit_clause is not None:
            matches = matches[: int(stmt._limit_clause.value)]
        if not matches:
            return None
        selected = stmt.selected_columns[0].key
        return getattr(matches[0], selected)

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        """Evaluate the recursive fork-lineage CTE in `owner_trust`."""
        assert params is not None and "start_digests" in params, stmt
        by_digest = {row.digest: row for row in self.rows}
        submitted_by = params["submitted_by"]
        out: dict[str, SimpleNamespace] = {}
        queue = list(params["start_digests"])
        while queue:
            digest = queue.pop(0)
            row = by_digest.get(digest)
            if row is None or digest in out:
                continue
            out[digest] = SimpleNamespace(
                digest=row.digest,
                contributor_id=row.contributor_id,
                state=row.state.value,
                visibility=row.visibility.value,
                parent_digest=row.forked_from_digest,
            )
            if (
                row.forked_from_digest is not None
                and row.state is not ReviewState.ACCEPTED
                and row.visibility is not TaskVisibility.BENCHMARK
                and row.contributor_id == submitted_by
            ):
                queue.append(row.forked_from_digest)
        return SimpleNamespace(all=lambda: list(out.values()))


def _hf_task(root, *, name: str, section: str) -> Any:
    """Write a minimal task requiring `${HF_TOKEN}` in *section*."""
    toml = (
        'schema_version = "1.4"\n'
        'artifacts = ["/app"]\n'
        "[task]\n"
        f'name = "{name}"\n'
        "[verifier]\n"
        'environment_mode = "separate"\n'
        "[environment]\n"
        'docker_image = "plain-env:0.1.0"\n'
        f"{section}\n"
        'HF_TOKEN = "${HF_TOKEN}"\n'
    )
    return _write(
        root, {"task.toml": toml, "tests/Dockerfile": "FROM plain-env:0.1.0\n"}
    )


def _api_with_session(session: _FakeTaskSession) -> httpx.AsyncClient:
    """Mount `/bundles` against *session* for pre-upload start-sheet checks."""
    app = FastAPI()
    app.include_router(bundles.router)

    async def principal(request: Request) -> Principal:
        """Sign in from request headers."""
        user = request.headers["x-test-user"]
        role = request.headers.get("x-test-role", Role.CONTRIBUTOR)
        return Principal(user_id=user, role=Role(role))

    app.dependency_overrides[deps.get_current_user] = principal
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.get_object_storage] = object
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.parametrize("section", ["[environment.env]", "[verifier.env]"])
async def test_stored_sheet_refuses_task_secret_on_unreviewed_foreign_fork(
    tmp_path, catalog, section
) -> None:
    """Stored fork of an unreviewed foreign task refuses HF_TOKEN with no cred read."""
    parent_digest = "sha256:" + "1" * 64
    fork_id = uuid4()
    session = _FakeTaskSession(
        [
            _task_row(
                org="stranger",
                name="orig",
                version=1,
                digest=parent_digest,
                contributor_id="stranger",
            ),
            _task_row(
                task_id=fork_id,
                org="author",
                name="forked",
                version=1,
                digest="sha256:" + "2" * 64,
                contributor_id="author",
                forked_from_digest=parent_digest,
            ),
        ]
    )
    task_dir = _hf_task(tmp_path / "task", name="author/forked", section=section)
    storage = LocalFileStorage(tmp_path / "store")
    archive = (await storage.put_dir_layered(task_dir)).digest
    catalog.saved["author"] = [_token()]

    lines = await start_sheet.stored_start_sheet(
        session, "author", storage, archive, task_id=fork_id
    )

    (key,) = _under(lines, "Keys")
    assert key.text == f"Missing: HF_TOKEN, named in {section}."
    assert key.fix == TASK_SECRET_REFUSAL
    assert catalog.credential_reads == []


async def test_task_route_and_ingest_response_enforce_stored_lineage(
    tmp_path, catalog, monkeypatch
) -> None:
    """Both `GET /tasks/{id}/start-sheet` and `ingest_response` forward `task_id`."""
    from ge_api.routers import tasks

    parent_digest = "sha256:" + "3" * 64
    fork_id = uuid4()
    fork_row = _task_row(
        task_id=fork_id,
        org="author",
        name="forked",
        version=1,
        digest="sha256:" + "4" * 64,
        contributor_id="author",
        forked_from_digest=parent_digest,
    )
    session = _FakeTaskSession(
        [
            _task_row(
                org="stranger",
                name="orig",
                version=1,
                digest=parent_digest,
                contributor_id="stranger",
            ),
            fork_row,
        ]
    )
    task_dir = _hf_task(
        tmp_path / "task", name="author/forked", section="[environment.env]"
    )
    storage = LocalFileStorage(tmp_path / "store")
    archive = (await storage.put_dir_layered(task_dir)).digest
    catalog.saved["author"] = [_token()]

    async def visible(*_):
        """The caller may read the stored task."""
        return archive

    async def fake_task_read(*_, **__):
        """Skip full task projection for this unit check."""
        return SimpleNamespace(task_id=fork_id)

    monkeypatch.setattr(tasks, "read_visible_task_digest", visible)
    monkeypatch.setattr(bundles, "task_read", fake_task_read)
    monkeypatch.setattr(bundles, "BundleIngestResponse", SimpleNamespace)
    monkeypatch.setattr(
        bundles, "ValidityGateRead", SimpleNamespace(model_validate=lambda _: None)
    )

    principal = Principal(user_id="author", role=Role.CONTRIBUTOR)
    route_read = await tasks.get_task_start_sheet(principal, session, storage, fork_id)
    ingest = await bundles.ingest_response(
        session,
        SimpleNamespace(
            task=fork_row,
            digest=fork_row.digest,
            archive_digest=archive,
            size_bytes=1,
            created=True,
            gate=None,
        ),
        principal,
        storage,
    )

    for lines in (route_read.lines, ingest.start_sheet):
        (key,) = _under(lines, "Keys")
        assert key.text == "Missing: HF_TOKEN, named in [environment.env]."
        assert key.fix == TASK_SECRET_REFUSAL
    assert catalog.credential_reads == []


@pytest.mark.parametrize("task_name", ["my-fork", "author/my-fork"])
@pytest.mark.parametrize("section", ["[environment.env]", "[verifier.env]"])
async def test_unsent_sheet_refuses_task_secret_on_own_unreviewed_fork(
    tmp_path, catalog, task_name, section
) -> None:
    """Bare and qualified previews inherit newest own fork lineage, no cred reads."""
    accepted_parent = "sha256:" + "5" * 64
    unreviewed_parent = "sha256:" + "6" * 64
    session = _FakeTaskSession(
        [
            _task_row(
                org="stranger",
                name="ok",
                version=1,
                digest=accepted_parent,
                contributor_id="stranger",
                state=ReviewState.ACCEPTED,
            ),
            _task_row(
                org="stranger",
                name="bad",
                version=1,
                digest=unreviewed_parent,
                contributor_id="stranger",
            ),
            # v1 had an accepted parent; v2 (newest) has an unreviewed foreign parent.
            _task_row(
                org="author",
                name="my-fork",
                version=1,
                digest="sha256:" + "7" * 64,
                contributor_id="author",
                forked_from_digest=accepted_parent,
            ),
            _task_row(
                org="author",
                name="my-fork",
                version=2,
                digest="sha256:" + "8" * 64,
                contributor_id="author",
                forked_from_digest=unreviewed_parent,
            ),
        ]
    )
    task_dir = _hf_task(tmp_path / "task", name=task_name, section=section)
    files = {
        p.relative_to(task_dir).as_posix(): p.read_text()
        for p in task_dir.rglob("*")
        if p.is_file()
    }
    catalog.saved["author"] = [_token()]

    response = await _post(_api_with_session(session), _tar(files), user="author")

    assert response.status_code == 200, response.text
    keys = [line for line in response.json()["lines"] if line["heading"] == "Keys"]
    assert keys == [
        {
            "heading": "Keys",
            "text": f"Missing: HF_TOKEN, named in {section}.",
            "fix": TASK_SECRET_REFUSAL,
        }
    ]
    assert catalog.credential_reads == []


async def test_accepted_parent_control_admits_stored_and_unsent_sheets(
    tmp_path, catalog
) -> None:
    """A fork of an accepted foreign task still reads the caller's saved HF_TOKEN."""
    accepted_parent = "sha256:" + "9" * 64
    fork_id = uuid4()
    session = _FakeTaskSession(
        [
            _task_row(
                org="stranger",
                name="accepted-parent",
                version=1,
                digest=accepted_parent,
                contributor_id="stranger",
                state=ReviewState.ACCEPTED,
            ),
            _task_row(
                task_id=fork_id,
                org="author",
                name="clean-fork",
                version=1,
                digest="sha256:" + "a" * 64,
                contributor_id="author",
                forked_from_digest=accepted_parent,
            ),
        ]
    )
    task_dir = _hf_task(
        tmp_path / "task", name="author/clean-fork", section="[environment.env]"
    )
    storage = LocalFileStorage(tmp_path / "store")
    archive = (await storage.put_dir_layered(task_dir)).digest
    files = {
        p.relative_to(task_dir).as_posix(): p.read_text()
        for p in task_dir.rglob("*")
        if p.is_file()
    }
    catalog.saved["author"] = [_token()]

    stored = await start_sheet.stored_start_sheet(
        session, "author", storage, archive, task_id=fork_id
    )
    response = await _post(_api_with_session(session), _tar(files), user="author")

    assert response.status_code == 200, response.text
    (stored_key,) = _under(stored, "Keys")
    assert stored_key.text == "Saved, filled from your Credentials: HF_TOKEN."
    assert stored_key.fix is None
    unsent_keys = [
        line for line in response.json()["lines"] if line["heading"] == "Keys"
    ]
    assert unsent_keys == [
        {
            "heading": "Keys",
            "text": "Saved, filled from your Credentials: HF_TOKEN.",
            "fix": None,
        }
    ]
    assert catalog.credential_reads == ["author", "author"]


async def test_unsent_sheet_admin_sees_foreign_fork_lineage_but_non_admin_does_not_leak(
    tmp_path, catalog
) -> None:
    """Admins versioning a foreign unreviewed fork get TASK_SECRET_REFUSAL; non-admins
    probing that private fork get no lineage refusal and no existence leak."""
    unreviewed_parent = "sha256:" + "b" * 64
    session = _FakeTaskSession(
        [
            _task_row(
                org="stranger",
                name="unreviewed",
                version=1,
                digest=unreviewed_parent,
                contributor_id="stranger",
            ),
            _task_row(
                org="alice",
                name="secret-fork",
                version=1,
                digest="sha256:" + "c" * 64,
                contributor_id="alice",
                visibility=TaskVisibility.PRIVATE,
                forked_from_digest=unreviewed_parent,
            ),
        ]
    )
    secret_dir = _hf_task(
        tmp_path / "secret", name="alice/secret-fork", section="[environment.env]"
    )
    absent_dir = _hf_task(
        tmp_path / "absent", name="alice/no-such-fork", section="[environment.env]"
    )
    secret_files = {
        p.relative_to(secret_dir).as_posix(): p.read_text()
        for p in secret_dir.rglob("*")
        if p.is_file()
    }
    absent_files = {
        p.relative_to(absent_dir).as_posix(): p.read_text()
        for p in absent_dir.rglob("*")
        if p.is_file()
    }
    catalog.saved["admin"] = [_token()]
    catalog.saved["bob"] = [_token()]

    admin_resp = await _post(
        _api_with_session(session),
        _tar(secret_files),
        user="admin",
        **{"x-test-role": Role.ADMIN},
    )
    bob_secret = await _post(_api_with_session(session), _tar(secret_files), user="bob")
    bob_absent = await _post(_api_with_session(session), _tar(absent_files), user="bob")

    assert admin_resp.status_code == 200, admin_resp.text
    admin_keys = [
        line for line in admin_resp.json()["lines"] if line["heading"] == "Keys"
    ]
    assert admin_keys == [
        {
            "heading": "Keys",
            "text": "Missing: HF_TOKEN, named in [environment.env].",
            "fix": TASK_SECRET_REFUSAL,
        }
    ]
    assert bob_secret.status_code == 200 and bob_absent.status_code == 200
    assert bob_secret.json()["lines"] == bob_absent.json()["lines"]
    bob_keys = [
        line for line in bob_secret.json()["lines"] if line["heading"] == "Keys"
    ]
    assert bob_keys == [
        {
            "heading": "Keys",
            "text": "Saved, filled from your Credentials: HF_TOKEN.",
            "fix": None,
        }
    ]
    assert catalog.credential_reads == ["bob", "bob"]
