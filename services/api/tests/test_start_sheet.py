"""STA-1574: the start sheet says what will start and what is missing, per task shape.

The five tasks are made-up.
"""

from __future__ import annotations

import io
import logging
import tarfile
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from ge_api import deps
from ge_api.routers import bundles
from ge_api.services import start_sheet
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.credential import CredentialKind, CredentialProvider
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
            "start.sh": "#!/bin/sh\n",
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

    async def image_map(_session, references, **_):
        """Map each reference unless the test calls it unpublished."""
        missing = [ref for ref in references if ref in unpublished]
        return {ref: ref for ref in references if ref not in unpublished}, missing

    async def credentials(_session, *, user_id, **_):
        """The reader's own saved credentials."""
        return saved.get(user_id, [])

    monkeypatch.setattr(start_sheet, "registry_image_map", image_map)
    monkeypatch.setattr(start_sheet, "list_credentials", credentials)
    return SimpleNamespace(saved=saved, unpublished=unpublished)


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
    assert launcher.text == "`start.sh` is not run here."
    assert "environment/docker-compose.yaml" in launcher.fix
    assert "[environment.healthcheck]" in launcher.fix
    (before,) = _under(lines, "Before the agents")
    assert before.text.startswith("No start-up step is set")
    assert "[environment.healthcheck]" in before.fix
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


async def test_a_team_in_its_own_terminals_starts_all_at_once(tmp_path) -> None:
    """With `terminal`, `on_message` holds back the prompt, not the start."""
    toml = _pinned_grader(tmp_path) / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            'ends_when = ["lead"]', 'ends_when = ["lead"]\nterminal = ["/opt/open"]'
        )
    )

    (agents,) = _under(await _sheet(tmp_path), "Agents")

    assert agents.text.startswith(
        "3 agents. Every CLI starts at once, through the task's `terminal` program. "
        "Opened without a prompt (on_message): seat1, seat2."
    )
    assert agents.fix is None


async def test_a_team_field_launch_refuses_is_said_in_its_words(tmp_path) -> None:
    """A field the hosted check does not know is named as launch names it."""
    toml = _pinned_grader(tmp_path) / "task.toml"
    toml.write_text(toml.read_text().replace('start = "now"', 'mystery = "tmux"'))

    refused = [line for line in _under(await _sheet(tmp_path), "Agents") if line.fix]

    assert refused[0].text == "a hosted team cannot use members.0.mystery"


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

    assert missing.text == "Missing: REVIEW_API_KEY."
    assert "judge" in missing.fix


async def test_compose_defaults_and_unclosed_variables_are_read_at_once(
    tmp_path,
) -> None:
    """Each default form is read as before, and unclosed `${` text stays fast."""
    path = _services(tmp_path) / "environment/docker-compose.yaml"
    path.write_text(
        path.read_text()
        + "    environment:\n"
        + "      A: ${A_API_KEY:-x} ${B_API_KEY-x} ${C_API_KEY:?say} $D_API_KEY\n"
        + "      E: ${E_API_KEY:-${F_API_KEY}}\n"
        + "      I: ${I_API_KEY:+set} ${J_API_KEY+set}\n"
        + f'      G: "{"${H_API_KEY-" * 600}"\n'
    )

    started = time.perf_counter()
    lines = _under(await _sheet(tmp_path), "Keys")

    # Backtracking took seconds on this much text, and holds every other request.
    assert time.perf_counter() - started < 1
    assert [line.text for line in lines if line.fix] == [
        "Missing: C_API_KEY.",
        "Missing: D_API_KEY.",
    ]
    assert lines[0].text.endswith(
        ": A_API_KEY, B_API_KEY, E_API_KEY, H_API_KEY, I_API_KEY, J_API_KEY."
    )


async def test_a_task_toml_harbor_cannot_read_is_a_line_not_an_error(tmp_path) -> None:
    """The sheet refuses nothing, so an unreadable task is said, never raised."""
    _write(tmp_path, {"task.toml": "[environment]\ncpus = 'many'\n", "start.sh": ""})

    lines = await _sheet(tmp_path)

    assert lines[0].text == "Harbor cannot read task.toml."
    assert "environment.cpus" in lines[0].fix
    assert [line.heading for line in lines] == ["Containers", "Launcher"]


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

    async def visible(*_):
        """Both users may read the task's files."""
        return digest

    monkeypatch.setattr(tasks, "read_visible_task_digest", visible)

    async def keys(user_id: str) -> list:
        """The Keys lines the task page gets for one reader."""
        session = SimpleNamespace(close=_nothing)
        principal = SimpleNamespace(user_id=user_id)
        read = await tasks.get_task_start_sheet(principal, session, storage, "t1")
        return _under(read.lines, "Keys")

    (mine,) = await keys("author")
    (theirs,) = await keys("reader")

    assert mine.text == "Saved, filled from your Credentials: HF_TOKEN."
    assert mine.fix is None
    assert theirs.text == "Missing: HF_TOKEN."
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

    assert key.text == "Missing: HF_TOKEN."
    assert key.fix == "The site cannot fill this name; give it a default in task.toml."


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
    stored = await start_sheet.stored_start_sheet(object(), "author", storage, digest)
    assert lines == [line.model_dump() for line in stored]
    assert lines[0]["text"].startswith("main: image plain-env:0.1.0")
    assert MARKER not in caplog.text and "plain-env" not in caplog.text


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

    async def sheet(*args):
        """Note when the sheet is read."""
        order.append("sheet")
        return await read_sheet(*args)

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
        task=SimpleNamespace(archive_digest="sha256:" + "0" * 64),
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
