"""A queued review job starts exactly one runner VM, its end deletes that VM, and
nothing else starts any; deliveries have GitHub's `workflow_job` shape and signature."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import subprocess
import typing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from ge_api.routers.review_runners import schedule_redelivery
from ge_api.services.review_runners import (
    CONTAINER_OPTIONS,
    MAX_RUN_SECONDS,
    REDELIVERY_DELAY_SECONDS,
    GithubRunners,
    ReviewJob,
    RunnerExists,
    RunnerShape,
    RunnerWithoutVm,
    launch,
    redeliver_after_start,
    redeliver_lost,
    retire,
    signature_matches,
)
from ge_api.settings import ApiSettings, get_api_settings
from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    DELETION_IN_PROGRESS,
    FAILED,
    QUEUED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    BatchJobExists,
    BatchJobMissing,
    BatchJobRequest,
    BatchJobView,
)

ROOT = Path(__file__).resolve().parents[3]
_ENTRYPOINT = ROOT / "images/review-runner/entrypoint.sh"
SECRET = "whsec_review_runner_fixture"
REPOSITORY = "acme/widgets"
IMAGE = "us-east1-docker.pkg.dev/proj/ge/review-runner@sha256:" + "a" * 64
ACCOUNT = "ge-review-runner@proj.iam.gserviceaccount.com"
#: What `runs-on` asks for: the pool's two labels and one naming this run alone.
LABELS = ("self-hosted", "review", "review-812-1")
JOB = ReviewJob("queued", 4242, REPOSITORY, 77, LABELS)
VM = "projects/proj/locations/us-east1/jobs/review-runner-4242"
SHAPE = RunnerShape(
    image=IMAGE,
    service_account=ACCOUNT,
    machine_type="e2-medium",
    project="proj",
    region="us-east1",
    boot_image="projects/proj/global/images/family/f",
    boot_disk_gb=50,
    network="global/networks/n",
    subnetwork="regions/us-east1/subnetworks/s",
    external_ip=False,
)


def delivery(
    *,
    action: str = "queued",
    labels: tuple[str, ...] = LABELS,
    runner_name: str | None = None,
) -> bytes:
    """A `workflow_job` body with the fields GitHub sends that the launcher reads."""
    return json.dumps(
        {
            "action": action,
            "workflow_job": {
                "id": JOB.job_id,
                "labels": list(labels),
                "runner_name": runner_name,
            },
            "repository": {"full_name": REPOSITORY},
            "installation": {"id": JOB.installation_id},
        }
    ).encode()


def sign(body: bytes, secret: str = SECRET) -> str:
    """The `X-Hub-Signature-256` value GitHub sends for *body*."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class FakeRunners:
    """GitHub's side: a job that waits or not, and a registry of runner names."""

    def __init__(
        self,
        *,
        queued: bool | list[bool] = True,
        ended: bool = False,
        busy: bool = False,
        remove_error: Exception | None = None,
    ) -> None:
        """*queued*: the job's state, or one answer per call (last kept); *ended*: it
        completed; *busy*: GitHub refuses removal; *remove_error*: fails a take-back."""
        self.queued = queued
        self.has_ended = ended
        self.busy = busy
        self.remove_error = remove_error
        self.registered: list[str] = []
        self.labels: list[tuple[str, ...]] = []
        self.removed: list[int | str] = []

    async def still_queued(self, job: ReviewJob) -> bool:
        """Report the job's state, the next listed answer when there are several."""
        if isinstance(self.queued, list):
            return self.queued.pop(0) if len(self.queued) > 1 else self.queued[0]
        return self.queued

    async def ended(self, job: ReviewJob) -> bool:
        """Report whether the job completed."""
        return self.has_ended

    async def register(self, job: ReviewJob) -> tuple[int, str]:
        """Register *job*'s runner, or refuse a name already taken."""
        if job.runner in self.registered:
            raise RunnerExists(job.runner)
        self.registered.append(job.runner)
        self.labels.append(job.labels)
        return 900 + len(self.registered), f"jit-{job.job_id}"

    async def remove(self, job: ReviewJob, runner_id: int) -> None:
        """Record the runner taken back by id, or fail as told."""
        if self.remove_error is not None:
            raise self.remove_error
        self.removed.append(runner_id)

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Take the job's runner back by name unless it is busy."""
        if self.busy:
            return False
        self.removed.append(job.runner)
        return True


class FakeBatch:
    """Batch's job API: records each request, or raises what it was told to."""

    def __init__(self, error: Exception | None = None) -> None:
        """*error* is raised by every create."""
        self.requests: list[BatchJobRequest] = []
        self.deleted: list[str] = []
        self.error = error
        #: A job id held in a state other than `RUNNING`, with no create behind it.
        self.states: dict[str, str] = {}

    async def create_job(self, request: BatchJobRequest) -> Any:
        """Record *request* as a created job."""
        if self.error is not None:
            raise self.error
        self.requests.append(request)
        return None

    async def get_job(self, name: str) -> BatchJobView:
        """Return the job held under this full name, `RUNNING` unless `states` says
        otherwise, else `BatchJobMissing`."""
        job_id = name.rsplit("/", 1)[1]
        if job_id not in {r.job_id for r in self.requests} | set(self.states):
            raise BatchJobMissing(name)
        state = self.states.get(job_id, RUNNING)
        return BatchJobView(name=name, uid=job_id, state=state)

    async def delete_job(self, name: str) -> None:
        """Record the job deleted."""
        self.deleted.append(name)


def wire(api_app, *, unset: str | None = None) -> tuple[FakeRunners, FakeBatch]:
    """Give the app the runner settings (*unset* names one to leave out) and fakes."""
    update: dict[str, Any] = {
        "review_runners_app_id": 5772031,
        "review_runners_private_key": SecretStr("unused-by-the-fakes"),
        "review_runners_webhook_secret": SecretStr(SECRET),
        "review_runners_image": IMAGE,
        "review_runners_service_account": ACCOUNT,
    }
    if unset is not None:
        update[unset] = None
    api_app.state.api_settings = get_api_settings().model_copy(update=update)
    services = api_app.state.services
    gcpbatch = services.settings.gcpbatch.model_copy(
        update={"project": "proj", "region": "us-east1"}
    )
    api_app.state.services = replace(
        services, settings=services.settings.model_copy(update={"gcpbatch": gcpbatch})
    )
    runners, batch = FakeRunners(), FakeBatch()
    api_app.state.review_runners_github = runners
    api_app.state.review_runners_batch = batch
    return runners, batch


async def post(
    client: httpx.AsyncClient,
    body: bytes,
    *,
    event: str = "workflow_job",
    signature: str | None = None,
) -> httpx.Response:
    """POST a delivery the way GitHub does: raw bytes, event and signature headers."""
    return await client.post(
        "/github/review-runners",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": sign(body) if signature is None else signature,
        },
    )


def test_a_delivery_signed_by_github_verifies() -> None:
    """The check is GitHub's own: HMAC-SHA256 of the raw body, hex, `sha256=` first."""
    body = delivery()
    assert signature_matches(SECRET, sign(body), body)
    assert not signature_matches(SECRET, sign(body), body + b" ")
    assert not signature_matches("other", sign(body), body)
    assert not signature_matches(SECRET, sign(body).replace("sha256=", "sha1="), body)
    assert not signature_matches(SECRET, "", body)
    assert not signature_matches(SECRET, "sha256=é", body)


async def test_a_queued_review_job_starts_one_runner_vm(client, api_app) -> None:
    """202, and the one Batch job runs the image bridged with no host path bound."""
    runners, batch = wire(api_app)

    response = await post(client, delivery())

    assert response.status_code == 202
    assert runners.registered == ["review-runner-4242"]
    # The runner carries the job's own labels, so no other job can take it.
    assert runners.labels == [LABELS]
    [request] = batch.requests
    assert request.job_id == "review-runner-4242"
    assert request.image == IMAGE
    assert request.service_account == ACCOUNT
    assert request.plain_env == {"RUNNER_JIT_CONFIG": "jit-4242"}
    assert request.secret_env == {}
    assert request.provisioning_model == "STANDARD"
    assert request.max_run_seconds == 65 * 60
    assert request.container_options == CONTAINER_OPTIONS
    assert "--privileged" not in CONTAINER_OPTIONS
    assert "--network host" not in CONTAINER_OPTIONS
    assert request.container_volumes == ()
    assert request.region == "us-east1"
    assert batch.deleted == []


def test_the_job_cannot_become_root_in_its_container() -> None:
    """Unmasked system paths make container root the VM's root, so none is offered."""
    assert "--security-opt no-new-privileges" in CONTAINER_OPTIONS
    # The job's Docker-in-Docker steps need these three; the VM is its boundary.
    assert "--security-opt seccomp=unconfined" in CONTAINER_OPTIONS
    assert "--security-opt apparmor=unconfined" in CONTAINER_OPTIONS
    assert "--security-opt systempaths=unconfined" in CONTAINER_OPTIONS
    lines = (ROOT / "images/review-runner/Dockerfile").read_text().splitlines()
    code = [line for line in lines if not line.lstrip().startswith("#")]
    assert not [line for line in code if "sudo" in line]
    # no-new-privileges keeps a non-root user non-root; it does not demote root.
    users = [line.rstrip() for line in code if line.startswith("USER ")]
    assert users[-1] == "USER runner"


def _stubbed_entrypoint(tmp_path: Path) -> Path:
    """The entrypoint with `run.sh` swapped for a stub that records args and env."""
    text = _ENTRYPOINT.read_text()
    real = "/home/runner/actions-runner/run.sh"
    assert text.count(real) == 1
    stub = tmp_path / "run.sh"
    stub.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {tmp_path}/args\nenv > {tmp_path}/env\n"
    )
    stub.chmod(0o755)
    copy = tmp_path / "entrypoint.sh"
    copy.write_text(text.replace(real, str(stub)))
    return copy


def test_the_entrypoint_hands_the_configuration_over_and_clears_it(
    tmp_path: Path,
) -> None:
    """The runner gets the configuration as its argument and no longer inherits it."""
    copy = _stubbed_entrypoint(tmp_path)

    subprocess.run(
        ["sh", str(copy)],
        env={"PATH": "/usr/bin:/bin", "RUNNER_JIT_CONFIG": "one-job"},
        check=True,
    )

    assert (tmp_path / "args").read_text().splitlines() == ["--jitconfig", "one-job"]
    env_lines = (tmp_path / "env").read_text().splitlines()
    assert not [line for line in env_lines if line.startswith("RUNNER_JIT_CONFIG=")]


def test_the_entrypoint_refuses_to_start_without_a_configuration(
    tmp_path: Path,
) -> None:
    """With no configuration the container exits non-zero and starts no runner."""
    copy = _stubbed_entrypoint(tmp_path)

    result = subprocess.run(
        ["sh", str(copy)], env={"PATH": "/usr/bin:/bin"}, check=False
    )

    assert result.returncode != 0
    assert not (tmp_path / "args").exists()


async def test_a_redelivery_starts_nothing_twice(client, api_app) -> None:
    """GitHub refuses the runner's name the second time, so 200 and still one job."""
    runners, batch = wire(api_app)

    first = await post(client, delivery())
    second = await post(client, delivery())

    assert (first.status_code, second.status_code) == (202, 200)
    assert len(batch.requests) == 1
    assert runners.removed == []


async def test_a_redelivery_for_a_runner_with_no_vm_answers_500(api_app) -> None:
    """GitHub holds the runner and Batch has no job: nothing started, so not 200."""
    runners, batch = wire(api_app)
    runners.registered.append(JOB.runner)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as strict:
        response = await post(strict, delivery())

    assert response.status_code == 500
    assert runners.removed == [] and batch.requests == []


async def test_a_delivery_for_a_job_that_no_longer_waits_starts_nothing(
    client, api_app
) -> None:
    """A `queued` delivery that arrives after the job ran or was cancelled is late."""
    runners, batch = wire(api_app)
    runners.queued = False

    response = await post(client, delivery())

    assert response.status_code == 200
    assert runners.registered == [] and batch.requests == []


async def test_a_finished_job_deletes_the_vm_that_ran_it(client, api_app) -> None:
    """The runner left GitHub by itself; only its Batch job is left to delete."""
    runners, batch = wire(api_app)

    response = await post(
        client, delivery(action="completed", runner_name="review-runner-4242")
    )

    assert response.status_code == 200
    assert batch.deleted == [VM]
    assert runners.removed == [] and batch.requests == []


async def test_a_job_cancelled_in_the_queue_takes_its_runner_and_vm_back(
    client, api_app
) -> None:
    """A newer push cancels a waiting review: its unused runner and VM both go."""
    runners, batch = wire(api_app)

    response = await post(client, delivery(action="completed"))

    assert response.status_code == 200
    assert runners.removed == ["review-runner-4242"]
    assert batch.deleted == [VM]


async def test_a_busy_runner_keeps_its_vm() -> None:
    """GitHub refuses to remove a runner that is running a job, so the VM stays."""
    runners, batch = FakeRunners(busy=True), FakeBatch()

    await retire(replace(JOB, action="completed"), runners, batch, SHAPE)

    assert batch.deleted == []


async def test_a_job_another_pool_ran_deletes_nothing() -> None:
    """A runner these VMs did not start has no Batch job of ours to delete."""
    runners, batch = FakeRunners(), FakeBatch()

    await retire(
        replace(JOB, action="completed", ran_on="beast-1"), runners, batch, SHAPE
    )

    assert batch.deleted == [] and runners.removed == []


@pytest.mark.parametrize(
    ("event", "body"),
    [
        ("workflow_job", delivery(labels=("ubuntu-latest",))),
        ("workflow_job", delivery(labels=("self-hosted", "beast"))),
        ("workflow_job", delivery(labels=("review",))),
        ("workflow_job", delivery(action="completed", labels=("ubuntu-latest",))),
        ("workflow_job", delivery(action="in_progress")),
        ("workflow_job", delivery(action="waiting")),
        ("ping", json.dumps({"zen": "Keep it logically awesome."}).encode()),
        ("workflow_run", delivery()),
        ("workflow_job", b"not json"),
        ("workflow_job", b"[]"),
    ],
    ids=[
        "hosted-label",
        "another-self-hosted-pool",
        "review-without-self-hosted",
        "a-hosted-job-ending",
        "in-progress",
        "waiting",
        "ping",
        "another-event",
        "not-json",
        "not-an-object",
    ],
)
async def test_any_other_signed_delivery_starts_and_deletes_nothing(
    client, api_app, event: str, body: bytes
) -> None:
    """200 so GitHub does not mark the hook failing, and no runner, no VM touched."""
    runners, batch = wire(api_app)

    response = await post(client, body, event=event)

    assert response.status_code == 200
    assert runners.registered == [] and runners.removed == []
    assert batch.requests == [] and batch.deleted == []


@pytest.mark.parametrize("case", ["tampered", "unsigned", "wrong-secret", "sha1"])
async def test_a_bad_signature_starts_nothing(client, api_app, case: str) -> None:
    """401 for a delivery GitHub did not sign: GitHub and Batch are never called."""
    runners, batch = wire(api_app)
    body = delivery()
    signature = {
        "tampered": sign(body + b" "),
        "unsigned": "",
        "wrong-secret": sign(body, "whsec_other"),
        "sha1": "sha1=" + hmac.new(SECRET.encode(), body, hashlib.sha1).hexdigest(),
    }[case]

    response = await post(client, body, signature=signature)

    assert response.status_code == 401
    assert runners.registered == [] and batch.requests == []


@pytest.mark.parametrize(
    "missing",
    [
        "review_runners_app_id",
        "review_runners_private_key",
        "review_runners_webhook_secret",
        "review_runners_image",
        "review_runners_service_account",
    ],
)
async def test_an_unset_setting_hides_the_route(client, api_app, missing: str) -> None:
    """404 until every setting is in place, so a half-configured host starts nothing."""
    runners, batch = wire(api_app, unset=missing)

    response = await post(client, delivery())

    assert response.status_code == 404
    assert runners.registered == [] and batch.requests == []


async def test_a_job_id_batch_still_holds_fails_the_start_and_frees_the_runner() -> (
    None
):
    """Batch has not finished deleting the old VM; the runner would never start, so
    the delivery fails instead of answering as a redelivery."""
    runners = FakeRunners()

    with pytest.raises(BatchJobExists, match="taken"):
        await launch(JOB, runners, FakeBatch(BatchJobExists("taken")), SHAPE)

    assert runners.removed == [901]


async def test_a_batch_failure_takes_the_runner_back_and_is_raised() -> None:
    """No VM means no runner left registered, and GitHub sees the delivery fail."""
    runners = FakeRunners()

    with pytest.raises(RuntimeError, match="quota"):
        await launch(JOB, runners, FakeBatch(RuntimeError("quota")), SHAPE)

    assert runners.removed == [901]


async def test_a_failed_take_back_does_not_hide_why_the_vm_never_started(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Batch's error is the one raised, and the runner left behind is logged."""
    runners = FakeRunners(remove_error=RuntimeError("github is down"))

    with pytest.raises(RuntimeError, match="quota"):
        await launch(JOB, runners, FakeBatch(RuntimeError("quota")), SHAPE)

    assert "review-runner-4242" in caplog.text


async def test_a_failed_take_back_of_a_held_job_id_still_raises_that_it_is_held(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The held id is the error raised, and the runner left behind is logged."""
    runners = FakeRunners(remove_error=RuntimeError("github is down"))

    with pytest.raises(BatchJobExists, match="taken"):
        await launch(JOB, runners, FakeBatch(BatchJobExists("taken")), SHAPE)

    assert "review-runner-4242" in caplog.text


async def test_a_runner_with_no_vm_fails_the_redelivery() -> None:
    """A held name reads as started only when its Batch job exists; none is removed."""
    runners, batch = FakeRunners(), FakeBatch()
    runners.registered.append(JOB.runner)

    with pytest.raises(RunnerWithoutVm, match="review-runner-4242"):
        await launch(JOB, runners, batch, SHAPE)

    assert runners.removed == [] and batch.requests == [] and batch.deleted == []


@pytest.mark.parametrize(
    "state",
    [FAILED, CANCELLED, SUCCEEDED, DELETION_IN_PROGRESS, CANCELLATION_IN_PROGRESS],
)
async def test_a_runner_whose_vm_job_cannot_run_the_job_fails_the_redelivery(
    state: str,
) -> None:
    """A Batch job that ended or is going away will not run this job: not 200."""
    runners, batch = FakeRunners(), FakeBatch()
    runners.registered.append(JOB.runner)
    batch.states[JOB.runner] = state

    with pytest.raises(RunnerWithoutVm, match=state):
        await launch(JOB, runners, batch, SHAPE)

    assert runners.removed == [] and batch.requests == [] and batch.deleted == []


@pytest.mark.parametrize("state", [QUEUED, SCHEDULED, RUNNING])
async def test_a_runner_whose_vm_job_is_live_reads_as_started(state: str) -> None:
    """A held name with a Batch job that can still run it is a redelivery: no 500."""
    runners, batch = FakeRunners(), FakeBatch()
    runners.registered.append(JOB.runner)
    batch.states[JOB.runner] = state

    launched = await launch(JOB, runners, batch, SHAPE)

    assert launched is False
    assert runners.removed == [] and batch.requests == [] and batch.deleted == []


# Review finding shown invalid: mypy accepts widening the annotation back to `str`,
# so only this test fails then; `get_type_hints` resolves string annotations, and
# both modules already use `from __future__ import annotations`.
def test_a_review_job_action_is_queued_or_completed() -> None:
    """The contract `review_job` enforces is in the type, so it cannot drift to str."""
    action = typing.get_type_hints(ReviewJob)["action"]

    assert action == typing.Literal["queued", "completed"]


# Review finding shown invalid: this test is not redundant. Nothing else loads the
# runner App's key in the env file's one-line form, and it fails when
# `review_runners_private_key` is dropped from `_unescape_pem`'s fields.
def test_the_runner_apps_escaped_key_loads_with_real_newlines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An env file holds the PEM on one line with `\\n` escapes; settings undo them."""
    monkeypatch.delenv("GE_API_REVIEW_RUNNERS_PRIVATE_KEY", raising=False)
    env_file = tmp_path / ".env"
    escaped = "-----BEGIN FIXTURE KEY-----\\nZml4dHVyZQ==\\n-----END FIXTURE KEY-----"
    env_file.write_text(f"GE_API_REVIEW_RUNNERS_PRIVATE_KEY={escaped}\n")

    settings = ApiSettings(_env_file=env_file)

    assert settings.review_runners_private_key is not None
    key = settings.review_runners_private_key.get_secret_value()
    assert key.splitlines() == [
        "-----BEGIN FIXTURE KEY-----",
        "Zml4dHVyZQ==",
        "-----END FIXTURE KEY-----",
    ]
    assert "\\n" not in key


async def test_a_failed_start_with_a_failed_take_back_fails_the_next_delivery() -> None:
    """Batch refused and GitHub kept the runner: the redelivery must not answer 200."""
    runners = FakeRunners(remove_error=RuntimeError("github is down"))
    batch = FakeBatch(RuntimeError("quota"))

    with pytest.raises(RuntimeError, match="quota"):
        await launch(JOB, runners, batch, SHAPE)
    with pytest.raises(RunnerWithoutVm):
        await launch(JOB, runners, batch, SHAPE)

    assert batch.requests == []


async def test_a_job_cancelled_while_its_vm_was_created_loses_both() -> None:
    """The `completed` delivery found nothing to delete, so `launch` undoes it."""
    runners, batch = FakeRunners(queued=[True, False], ended=True), FakeBatch()

    launched = await launch(JOB, runners, batch, SHAPE)

    assert launched is False
    assert runners.removed == ["review-runner-4242"]
    assert batch.deleted == [VM]


async def test_a_job_that_started_while_its_vm_was_created_keeps_it() -> None:
    """A busy runner is running the job, so its VM stays and the start stands."""
    runners = FakeRunners(queued=[True, False], ended=True, busy=True)
    batch = FakeBatch()

    launched = await launch(JOB, runners, batch, SHAPE)

    assert launched is True
    assert runners.removed == [] and batch.deleted == []


async def test_a_job_another_runner_took_keeps_its_own_runner() -> None:
    """Jobs sharing labels may swap runners, so this idle runner serves the other."""
    runners, batch = FakeRunners(queued=[True, False], ended=False), FakeBatch()

    launched = await launch(JOB, runners, batch, SHAPE)

    assert launched is True
    assert runners.removed == [] and batch.deleted == []


@pytest.fixture(scope="module")
def app_key() -> tuple[str, Any]:
    """A throwaway RSA key as PEM, and its public half to check the App's token."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


class GitHub:
    """GitHub's REST API for one repository's runners, as a mock transport."""

    def __init__(self, *, status: str = "queued", runners: list[dict] | None = None):
        """*status* is the job's; *runners* are the ones the repository lists."""
        self.status = status
        self.runners = runners or []
        self.delete_status = 204
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer the token, job, JIT, list and delete calls."""
        self.seen.append(request)
        path = request.url.path
        if path == "/app/installations/77/access_tokens":
            return httpx.Response(201, json={"token": "ghs_fixture"})
        if path == "/repos/acme/widgets/actions/jobs/4242":
            return httpx.Response(200, json={"status": self.status})
        if path.endswith("/generate-jitconfig"):
            taken = any(r["name"] == JOB.runner for r in self.runners)
            if taken:
                return httpx.Response(409, json={"message": "Already exists"})
            return httpx.Response(
                201, json={"runner": {"id": 31}, "encoded_jit_config": "abc=="}
            )
        if request.method == "DELETE":
            return httpx.Response(self.delete_status)
        return httpx.Response(200, json={"runners": self.runners})


async def test_the_app_asks_github_for_a_one_job_runner_on_that_repository(
    app_key,
) -> None:
    """One token for the one repository, then the job's state and the JIT call."""
    pem, public = app_key
    github = GitHub()

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        runners = GithubRunners(5772031, pem, client)
        waiting = await runners.still_queued(JOB)
        registered = await runners.register(JOB)

    assert waiting is True
    assert registered == (31, "abc==")
    token, _job, jit = github.seen
    claims = jwt.decode(
        token.headers["authorization"].removeprefix("Bearer "),
        public,
        algorithms=["RS256"],
    )
    assert claims["iss"] == "5772031"
    assert json.loads(token.content) == {
        "repositories": ["widgets"],
        "permissions": {"administration": "write", "actions": "read"},
    }
    assert jit.url.path == "/repos/acme/widgets/actions/runners/generate-jitconfig"
    assert jit.headers["authorization"] == "Bearer ghs_fixture"
    assert json.loads(jit.content) == {
        "name": "review-runner-4242",
        "runner_group_id": 1,
        "labels": list(LABELS),
    }


@pytest.mark.parametrize("status", ["in_progress", "completed"])
async def test_a_job_github_reports_started_or_ended_is_not_waiting(
    app_key, status: str
) -> None:
    """Only `queued` counts as waiting."""
    pem, _ = app_key
    transport = httpx.MockTransport(GitHub(status=status))

    async with httpx.AsyncClient(transport=transport) as client:
        assert await GithubRunners(5772031, pem, client).still_queued(JOB) is False


@pytest.mark.parametrize(
    ("status", "ended"),
    [("queued", False), ("in_progress", False), ("completed", True)],
)
async def test_only_a_completed_job_has_ended(
    app_key, status: str, ended: bool
) -> None:
    """A job another runner took is `in_progress`, so it has not ended."""
    pem, _ = app_key
    transport = httpx.MockTransport(GitHub(status=status))

    async with httpx.AsyncClient(transport=transport) as client:
        assert await GithubRunners(5772031, pem, client).ended(JOB) is ended


async def test_a_runner_name_github_already_holds_is_a_redelivery(app_key) -> None:
    """GitHub's 409 for a taken name is the redelivery signal, not an error."""
    pem, _ = app_key
    github = GitHub(runners=[{"id": 31, "name": JOB.runner}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        with pytest.raises(RunnerExists):
            await GithubRunners(5772031, pem, client).register(JOB)


@pytest.mark.parametrize(
    ("listed", "delete_status", "removed", "deletes"),
    [
        ([{"id": 31, "name": "review-runner-4242", "busy": False}], 204, True, ["31"]),
        ([{"id": 31, "name": "review-runner-4242", "busy": True}], 204, False, []),
        ([{"id": 31, "name": "review-runner-4242", "busy": False}], 422, False, ["31"]),
        (
            [
                {"id": 8, "name": "beast-1", "busy": True},
                {"id": 9, "name": "review-runner-42", "busy": False},
            ],
            204,
            True,
            [],
        ),
        ([], 204, True, []),
    ],
    ids=["idle", "busy", "refused", "only-other-runners", "none-listed"],
)
async def test_an_unused_runner_is_removed_by_its_own_name(
    app_key, listed: list[dict], delete_status: int, removed: bool, deletes: list[str]
) -> None:
    """Only the runner named for the job is deleted; a busy one is GitHub's to keep."""
    pem, _ = app_key
    github = GitHub(runners=listed)
    github.delete_status = delete_status

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        result = await GithubRunners(5772031, pem, client).remove_unused(JOB)

    assert result is removed
    assert [
        r.url.path.rsplit("/", 1)[1] for r in github.seen if r.method == "DELETE"
    ] == deletes
    listing = next(r for r in github.seen if r.url.path.endswith("/actions/runners"))
    assert dict(listing.url.params) == {"name": "review-runner-4242"}


NOW = datetime(2026, 11, 16, 18, 20, tzinfo=UTC)


def hook_delivery(
    delivery_id: int,
    *,
    minutes_ago: float = 2,
    status_code: int = 500,
    event: str = "workflow_job",
    guid: str | None = None,
    redelivery: bool = False,
) -> dict[str, Any]:
    """One entry of GitHub's `GET /app/hook/deliveries`, as the REST docs list it."""
    delivered = NOW - timedelta(minutes=minutes_ago)
    return {
        "id": delivery_id,
        "guid": guid or f"guid-{delivery_id}",
        "delivered_at": delivered.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "redelivery": redelivery,
        "duration": 10.01 if status_code != 200 else 0.4,
        "status": "OK"
        if status_code == 200
        else f"Invalid HTTP Response: {status_code}",
        "status_code": status_code,
        "event": event,
        "action": "completed",
        "installation_id": 77,
        "repository_id": 1,
        "throttled_at": None,
    }


class FakeDeliveries:
    """GitHub's delivery record: newest-first pages, and each redelivery asked for."""

    def __init__(
        self,
        *pages: list[dict[str, Any]],
        error: Exception | None = None,
        refused: tuple[int, ...] = (),
    ) -> None:
        """*pages* are served in order by cursor; *error* fails every listing and
        *refused* names the delivery ids GitHub answers 422 to."""
        self.pages = list(pages)
        self.error = error
        self.refused = refused
        self.requested: list[str | None] = []
        self.redelivered: list[int] = []

    async def deliveries(
        self, cursor: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Serve the page this cursor names, and the cursor of the one after it."""
        self.requested.append(cursor)
        if self.error is not None:
            raise self.error
        index = int(cursor or 0)
        more = str(index + 1) if index + 1 < len(self.pages) else None
        return self.pages[index], more

    async def redeliver(self, delivery_id: int) -> None:
        """Record the delivery GitHub was asked to send again, or refuse it."""
        if delivery_id in self.refused:
            raise httpx.HTTPStatusError(
                "422 Unprocessable Entity",
                request=httpx.Request("POST", "https://api.github.com/app/hook"),
                response=httpx.Response(422),
            )
        self.redelivered.append(delivery_id)


async def test_a_failed_delivery_inside_the_window_is_redelivered_once() -> None:
    """The lost `completed` of 2026-11-16: a 500 after 10 s, two minutes back."""
    github = FakeDeliveries([hook_delivery(7, minutes_ago=2)])

    asked = await redeliver_lost(github, NOW)

    assert github.redelivered == [7]
    assert asked == 1


@pytest.mark.parametrize("status_code", [500, 503, 0, 302])
async def test_any_answer_but_a_2xx_counts_as_lost(status_code: int) -> None:
    """A timeout, a relay's 503 or a redirect away from the route handled nothing."""
    github = FakeDeliveries([hook_delivery(7, status_code=status_code)])

    await redeliver_lost(github, NOW)

    assert github.redelivered == [7]


@pytest.mark.parametrize("status_code", [200, 202])
async def test_a_delivery_the_route_answered_is_left_alone(status_code: int) -> None:
    """The route answers 202 for a runner it started and 200 for the rest."""
    github = FakeDeliveries([hook_delivery(7, status_code=status_code)])

    assert await redeliver_lost(github, NOW) == 0
    assert github.redelivered == []


async def test_a_delivery_whose_redelivery_succeeded_is_not_sent_again() -> None:
    """A redelivery shares its original's guid, so the guid's 200 closes both."""
    github = FakeDeliveries(
        [
            hook_delivery(9, minutes_ago=1, status_code=200, guid="g", redelivery=True),
            hook_delivery(7, minutes_ago=3, guid="g"),
        ]
    )

    await redeliver_lost(github, NOW)

    assert github.redelivered == []


async def test_a_delivery_whose_redelivery_failed_too_is_asked_for_once() -> None:
    """Two failed attempts of one guid are one lost delivery, not two."""
    github = FakeDeliveries(
        [
            hook_delivery(9, minutes_ago=1, guid="g", redelivery=True),
            hook_delivery(7, minutes_ago=3, guid="g"),
        ]
    )

    await redeliver_lost(github, NOW)

    assert github.redelivered == [9]


async def test_a_failed_delivery_of_another_event_is_left_alone() -> None:
    """Only `workflow_job` reaches the route; a failed `push` or `ping` is not ours."""
    github = FakeDeliveries(
        [
            hook_delivery(7, event="push"),
            hook_delivery(8, event="ping"),
        ]
    )

    assert await redeliver_lost(github, NOW) == 0
    assert github.redelivered == []


async def test_a_delivery_older_than_a_vm_may_live_stops_the_paging() -> None:
    """Inside the launcher's 65 minutes is lost to this start; older, and later pages
    are never asked for."""
    inside = MAX_RUN_SECONDS / 60 - 1
    github = FakeDeliveries(
        [
            hook_delivery(7, minutes_ago=inside),
            hook_delivery(8, minutes_ago=inside + 2),
        ],
        [hook_delivery(9, minutes_ago=inside + 3)],
    )

    await redeliver_lost(github, NOW)

    assert github.redelivered == [7]
    assert github.requested == [None]


async def test_the_listing_is_followed_by_cursor_until_the_window_ends() -> None:
    """A failed delivery on the second page is found; the oldest is asked for first,
    so a lost `queued` goes out before the `completed` that followed it."""
    github = FakeDeliveries(
        [hook_delivery(8, minutes_ago=1)],
        [hook_delivery(7, minutes_ago=5), hook_delivery(6, minutes_ago=200)],
        [hook_delivery(5, minutes_ago=300)],
    )

    await redeliver_lost(github, NOW)

    assert github.requested == [None, "1"]
    assert github.redelivered == [7, 8]


async def test_a_delivery_github_refuses_does_not_stop_the_others() -> None:
    """The oldest lost delivery answered 422 must not hide the two lost after it."""
    github = FakeDeliveries(
        [
            hook_delivery(9, minutes_ago=1),
            hook_delivery(8, minutes_ago=2),
            hook_delivery(7, minutes_ago=3),
        ],
        refused=(7,),
    )

    asked = await redeliver_lost(github, NOW)

    assert github.redelivered == [8, 9]
    assert asked == 2


async def test_github_being_unreachable_does_not_raise_out_of_the_startup_task(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The task logs the failure and ends; startup never sees it."""
    github = FakeDeliveries(error=httpx.ConnectError("no route to api.github.com"))

    with caplog.at_level(logging.ERROR):
        await redeliver_after_start(github, delay=0)

    assert github.requested == [None]
    assert "not redelivered" in caplog.text


async def test_the_startup_task_waits_past_githubs_timeout_before_asking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One wait, longer than GitHub's 10 s, and only then the listing."""
    events: list[str] = []
    github = FakeDeliveries([hook_delivery(7)])
    listing = github.deliveries

    async def sleep(seconds: float) -> None:
        events.append(f"sleep {seconds}")

    async def recorded(cursor: str | None) -> Any:
        events.append("list")
        return await listing(cursor)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(github, "deliveries", recorded)

    await redeliver_after_start(github)

    assert REDELIVERY_DELAY_SECONDS > 10
    assert events == [f"sleep {REDELIVERY_DELAY_SECONDS}", "list"]
    assert github.redelivered == [7]


@pytest.mark.parametrize(
    "missing",
    [
        None,
        "review_runners_app_id",
        "review_runners_private_key",
        "review_runners_webhook_secret",
        "review_runners_image",
        "review_runners_service_account",
    ],
)
async def test_the_startup_task_exists_only_where_the_route_answers(
    api_app, missing: str | None
) -> None:
    """The route's own condition: with any setting unset nothing is scheduled, so
    nothing is asked of GitHub."""
    wire(api_app, unset=missing)
    api = api_app.state.api_settings
    batch = api_app.state.services.settings.gcpbatch

    tasks = schedule_redelivery(api, batch)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    assert len(tasks) == (1 if missing is None else 0)


class GitHubHooks:
    """GitHub's App webhook delivery API, as a mock transport."""

    def __init__(self, *, redeliver_status: int = 202) -> None:
        """*redeliver_status* is what a redelivery request is answered with."""
        self.redeliver_status = redeliver_status
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer the listing, linking its second page, and redeliveries."""
        self.seen.append(request)
        if request.method == "POST":
            return httpx.Response(self.redeliver_status, json={})
        if request.url.params.get("cursor") == "v1_2":
            return httpx.Response(200, json=[hook_delivery(5)])
        link = (
            "<https://api.github.com/app/hook/deliveries"
            '?per_page=100&cursor=v1_2>; rel="next"'
        )
        return httpx.Response(
            200, json=[hook_delivery(7), hook_delivery(6)], headers={"Link": link}
        )


async def test_the_app_lists_its_deliveries_with_its_own_token_and_follows_the_cursor(
    app_key,
) -> None:
    """An App JWT (not an installation token), 100 a page, the cursor from `Link`."""
    pem, public = app_key
    github = GitHubHooks()

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        hooks = GithubRunners(5772031, pem, client)
        first, cursor = await hooks.deliveries(None)
        second, last = await hooks.deliveries(cursor)

    assert [d["id"] for d in first] == [7, 6] and cursor == "v1_2"
    assert [d["id"] for d in second] == [5] and last is None
    page_one, page_two = github.seen
    assert page_one.url.path == "/app/hook/deliveries"
    assert dict(page_one.url.params) == {"per_page": "100"}
    assert dict(page_two.url.params) == {"per_page": "100", "cursor": "v1_2"}
    claims = jwt.decode(
        page_one.headers["authorization"].removeprefix("Bearer "),
        public,
        algorithms=["RS256"],
    )
    assert claims["iss"] == "5772031"


async def test_the_app_asks_github_to_redeliver_by_delivery_id(app_key) -> None:
    """`POST /app/hook/deliveries/{id}/attempts` with the App's JWT, answered 202."""
    pem, public = app_key
    github = GitHubHooks()

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        await GithubRunners(5772031, pem, client).redeliver(4242)

    [request] = github.seen
    assert request.method == "POST"
    assert request.url.path == "/app/hook/deliveries/4242/attempts"
    claims = jwt.decode(
        request.headers["authorization"].removeprefix("Bearer "),
        public,
        algorithms=["RS256"],
    )
    assert claims["iss"] == "5772031"


async def test_a_redelivery_github_refuses_is_an_error(app_key) -> None:
    """A 422 (GitHub's spam guard or an expired delivery) is raised, not swallowed."""
    pem, _ = app_key
    github = GitHubHooks(redeliver_status=422)

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await GithubRunners(5772031, pem, client).redeliver(4242)
