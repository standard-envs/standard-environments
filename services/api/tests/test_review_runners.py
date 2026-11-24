"""A queued review job starts exactly one runner VM, its end deletes that VM, and
nothing else starts any; deliveries have GitHub's `workflow_job` shape and signature."""

from __future__ import annotations

import hashlib
import hmac
import json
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

from ge_api.services.review_runners import (
    CONTAINER_OPTIONS,
    GithubRunners,
    ReviewJob,
    RunnerExists,
    RunnerShape,
    RunnerWithoutVm,
    launch,
    relaunch,
    relaunch_waiting,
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

    async def held(self, job: ReviewJob) -> bool:
        """Whether a runner is registered under the job's runner name."""
        return job.runner in self.registered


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


@pytest.mark.parametrize(
    ("listed", "held"),
    [
        ([{"id": 31, "name": "review-runner-4242", "busy": False}], True),
        ([{"id": 9, "name": "review-runner-42", "busy": False}], False),
        ([], False),
    ],
    ids=["named", "only-other-runners", "none-listed"],
)
async def test_a_runner_name_is_held_only_by_the_runner_of_that_name(
    app_key, listed: list[dict], held: bool
) -> None:
    """Only a runner listed under the job's exact name holds it, whatever else the
    listing returns."""
    pem, _ = app_key
    github = GitHub(runners=listed)

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        assert await GithubRunners(5772031, pem, client).held(JOB) is held

    listing = next(r for r in github.seen if r.url.path.endswith("/actions/runners"))
    assert dict(listing.url.params) == {"name": "review-runner-4242"}


#: A reconcile pass's clock: a job queued before 09:55 has waited past five minutes.
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
LEFT = ReviewJob("completed", 4242, REPOSITORY, 77, ())


class FakeInstalled(FakeRunners):
    """GitHub's side of a reconcile pass over one repository, with runner names it
    already holds; removing a runner frees its name, as GitHub does."""

    def __init__(
        self,
        *,
        waiting: tuple[ReviewJob, ...] = (),
        left: tuple[ReviewJob, ...] = (),
        held: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> None:
        """*waiting* and *left* are what the pass lists; *held* are taken names."""
        super().__init__(**kwargs)
        self.jobs_waiting, self.jobs_left = list(waiting), list(left)
        self.registered.extend(held)
        self.asked_before: list[datetime] = []

    async def installations(self) -> list[int]:
        """The App's one installation."""
        return [77]

    async def repositories(self, installation_id: int) -> list[str]:
        """The one repository that installation covers."""
        return [REPOSITORY]

    async def runs(self, installation_id: int, repository: str) -> list[int]:
        """The repository's one active run."""
        return [1]

    async def waiting(
        self,
        installation_id: int,
        repository: str,
        run_id: int,
        queued_before: datetime,
    ) -> list[ReviewJob]:
        """The waiting jobs, recording the cut-off the pass asked with."""
        self.asked_before.append(queued_before)
        return self.jobs_waiting

    async def left_over(self, installation_id: int, repository: str) -> list[ReviewJob]:
        """The ended jobs whose runner is still listed."""
        return self.jobs_left

    async def remove(self, job: ReviewJob, runner_id: int) -> None:
        """Take the runner back by id and free its name, as GitHub does."""
        await super().remove(job, runner_id)
        if job.runner in self.registered:
            self.registered.remove(job.runner)

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Take the runner back and free its name unless it is busy."""
        removed = await super().remove_unused(job)
        if removed and job.runner in self.registered:
            self.registered.remove(job.runner)
        return removed


async def test_a_job_whose_queued_delivery_was_lost_starts_on_the_next_pass() -> None:
    """The route started nothing for it; the pass registers its runner and VM, and
    asks only for jobs that have waited five minutes."""
    github, batch = FakeInstalled(waiting=(JOB,)), FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 1

    assert github.registered == [JOB.runner]
    assert [request.job_id for request in batch.requests] == [JOB.runner]
    assert github.asked_before == [datetime(2026, 11, 24, 9, 55, tzinfo=UTC)]


async def test_a_held_name_with_no_vm_is_cleared_then_started_in_one_pass() -> None:
    """A redelivery fails here with 500 and starts nothing; the pass removes the
    leftover runner and starts the job."""
    github, batch = FakeInstalled(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 1

    assert github.removed == [JOB.runner]
    assert github.registered == [JOB.runner]
    assert [request.job_id for request in batch.requests] == [JOB.runner]


@pytest.mark.parametrize(
    ("state", "deleted"),
    [
        (FAILED, [VM]),
        (CANCELLED, [VM]),
        (SUCCEEDED, [VM]),
        (DELETION_IN_PROGRESS, []),
    ],
)
async def test_a_held_name_whose_vm_cannot_run_the_job_is_cleared_for_a_later_pass(
    state: str, deleted: list[str]
) -> None:
    """Batch keeps the id until its delete ends, so this pass frees the runner and
    deletes the VM job once, and starts nothing."""
    github, batch = FakeInstalled(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()
    batch.states[JOB.runner] = state

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [JOB.runner]
    assert batch.deleted == deleted
    assert batch.requests == []


@pytest.mark.parametrize("state", [QUEUED, SCHEDULED, RUNNING])
async def test_a_held_name_whose_vm_is_still_coming_is_left_alone(state: str) -> None:
    """A slow VM's runner is not taken back from under it."""
    github, batch = FakeInstalled(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()
    batch.states[JOB.runner] = state

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [] and batch.deleted == [] and batch.requests == []


async def test_a_busy_held_runner_is_left_alone() -> None:
    """GitHub says it is running a job, so neither it nor any VM is touched."""
    github = FakeInstalled(waiting=(JOB,), held=(JOB.runner,), busy=True)
    batch = FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [] and batch.deleted == [] and batch.requests == []


@pytest.mark.parametrize(
    ("state", "deleted"),
    [(RUNNING, [VM]), (FAILED, [VM]), (DELETION_IN_PROGRESS, [])],
)
async def test_a_batch_job_left_with_no_runner_is_deleted_for_a_later_pass(
    state: str, deleted: list[str]
) -> None:
    """A late delivery's VM holds the id after its runner was taken back, so that
    VM can serve nobody: the pass deletes it once, and the job starts later."""
    github, batch = FakeInstalled(waiting=(JOB,)), FakeBatch(BatchJobExists(VM))
    batch.states[JOB.runner] = state

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [901]
    assert batch.deleted == deleted


async def test_a_runner_its_ended_job_left_is_removed_with_its_vm() -> None:
    """The job's `completed` delivery was lost or found nothing; the pass retires it."""
    github, batch = FakeInstalled(left=(LEFT,)), FakeBatch()

    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert github.removed == [JOB.runner]
    assert batch.deleted == [VM]


async def test_one_jobs_failure_skips_no_other_and_fails_the_pass() -> None:
    """Every waiting job gets its start; the failure is raised once they ran."""
    other = ReviewJob("queued", 4343, REPOSITORY, 77, LABELS)

    class FailsFirst(FakeBatch):
        """Batch refuses the first job's VM only."""

        async def create_job(self, request: BatchJobRequest) -> Any:
            """Refuse `review-runner-4242`, record the rest."""
            if request.job_id == JOB.runner:
                raise RuntimeError("quota")
            return await super().create_job(request)

    github, batch = FakeInstalled(waiting=(JOB, other)), FailsFirst()

    with pytest.raises(RuntimeError, match="review-runner-4242: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [other.runner]


class Estate:
    """GitHub's REST API for an App installed on one repository, as a mock transport:
    runs by status with their open pull requests and jobs, the runners, job states."""

    def __init__(
        self,
        *,
        runs: dict[str, list[dict]] | None = None,
        jobs: dict[int, list[dict]] | None = None,
        runners: list[dict] | None = None,
        states: dict[int, str] | None = None,
    ) -> None:
        """Each argument is what GitHub lists or reports for this repository; a run
        with no entry in *jobs* answers its job list with a 502."""
        self.runs, self.jobs = runs or {}, jobs or {}
        self.runners, self.states = runners or [], states or {}
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer the token, installation, run, job and runner calls."""
        self.seen.append(request)
        path = request.url.path
        if path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_fixture"})
        if path == "/app/installations":
            suspended = {"id": 76, "suspended_at": "2026-11-20T00:00:00Z"}
            return httpx.Response(
                200, json=[suspended, {"id": 77, "suspended_at": None}]
            )
        if path == "/installation/repositories":
            return httpx.Response(
                200, json={"repositories": [{"full_name": REPOSITORY}]}
            )
        if path == "/repos/acme/widgets/actions/runs":
            status = request.url.params["status"]
            return httpx.Response(
                200, json={"workflow_runs": self.runs.get(status, [])}
            )
        if path.startswith("/repos/acme/widgets/actions/runs/"):
            run_id = int(path.split("/")[-2])
            if run_id not in self.jobs:
                return httpx.Response(502, json={"message": "Server Error"})
            return httpx.Response(200, json={"jobs": self.jobs[run_id]})
        if path.endswith("/actions/runners/generate-jitconfig"):
            registered = {"runner": {"id": 901}, "encoded_jit_config": "jit-config"}
            return httpx.Response(201, json=registered)
        if path.startswith("/repos/acme/widgets/actions/jobs/"):
            job_id = int(path.rsplit("/", 1)[1])
            if job_id not in self.states:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"status": self.states[job_id]})
        return httpx.Response(200, json={"runners": self.runners})


def _job(job_id: int, created_at: str, *, status: str = "queued", labels=LABELS):
    """One entry of a run's job list, in the fields GitHub sends that the pass reads."""
    return {
        "id": job_id,
        "status": status,
        "labels": list(labels),
        "created_at": created_at,
    }


async def test_only_an_old_waiting_review_job_on_an_open_pull_request_is_waiting(
    app_key,
) -> None:
    """A young job, a started job and another pool's job are left alone, and so is a
    job whose pull request closed: GitHub then lists no pull request on its run."""
    pem, _ = app_key
    later = replace(JOB, job_id=4270)
    estate = Estate(
        runs={
            "queued": [
                {"id": 1, "pull_requests": [{"number": 10}]},
                {"id": 2, "pull_requests": []},
            ],
            # A run whose first job finished is in progress while its review job waits.
            "in_progress": [{"id": 4, "pull_requests": [{"number": 12}]}],
        },
        jobs={
            1: [
                _job(4242, "2026-11-24T09:50:00Z"),
                _job(4243, "2026-11-24T09:57:00Z"),
                _job(4244, "2026-11-24T09:50:00Z", status="in_progress"),
                _job(4245, "2026-11-24T09:50:00Z", labels=("ubuntu-latest",)),
            ],
            2: [_job(4250, "2026-11-24T09:50:00Z")],
            4: [
                _job(4269, "2026-11-24T09:40:00Z", status="completed"),
                _job(4270, "2026-11-24T09:50:00Z"),
            ],
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        installed = await github.installations()
        repositories = await github.repositories(77)
        runs = await github.runs(77, REPOSITORY)
        cutoff = NOW - timedelta(minutes=5)
        waiting = [
            job
            for run in runs
            for job in await github.waiting(77, REPOSITORY, run, cutoff)
        ]

    # A suspended installation cannot mint a token, so the pass never asks it.
    assert installed == [77]
    assert repositories == [REPOSITORY]
    assert not any("/installations/76/" in r.url.path for r in estate.seen)
    assert runs == [1, 4]
    assert waiting == [JOB, later]
    asked = [
        r.url.params["status"] for r in estate.seen if r.url.path.endswith("/runs")
    ]
    assert asked == ["queued", "in_progress"]


async def test_a_left_over_runner_is_an_idle_review_runner_whose_job_ended(
    app_key,
) -> None:
    """A runner whose job still waits is a VM coming up, a busy one is GitHub's, and
    another pool's runner is not ours."""
    pem, _ = app_key
    estate = Estate(
        runners=[
            {"id": 31, "name": "review-runner-4242", "busy": False},
            {"id": 32, "name": "review-runner-4243", "busy": False},
            {"id": 33, "name": "review-runner-4244", "busy": True},
            {"id": 34, "name": "beast-1", "busy": False},
        ],
        states={4242: "completed", 4243: "queued", 4244: "completed"},
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        left = await GithubRunners(5772031, pem, client).left_over(77, REPOSITORY)

    assert left == [LEFT]


async def test_a_runner_only_named_like_ours_is_never_taken_for_one(app_key) -> None:
    """Anyone who administers an installed repository can name a runner: a name that
    is no job number, a zero-padded one, or one naming no job here is skipped."""
    pem, _ = app_key
    estate = Estate(
        runners=[
            {"id": 35, "name": "review-runner-abc", "busy": False},
            {"id": 36, "name": "review-runner-04242", "busy": False},
            {"id": 37, "name": "review-runner-9999", "busy": False},
            {"id": 38, "name": "review-runner-+4242", "busy": False},
            {"id": 31, "name": "review-runner-4242", "busy": False},
        ],
        states={4242: "completed"},
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        left = await GithubRunners(5772031, pem, client).left_over(77, REPOSITORY)

    assert left == [LEFT]


async def test_one_repositorys_failure_skips_no_other_repository() -> None:
    """A repository GitHub will not list for still lets the next one's jobs start,
    and the pass fails once every repository was read."""
    other = ReviewJob("queued", 5151, "acme/gadgets", 78, LABELS)

    class TwoRepositories(FakeInstalled):
        """The App on two repositories, the first of which cannot be listed."""

        async def installations(self) -> list[int]:
            """Widgets' installation first, then gadgets'."""
            return [77, 78]

        async def repositories(self, installation_id: int) -> list[str]:
            """Each installation's one repository."""
            return [REPOSITORY if installation_id == 77 else "acme/gadgets"]

        async def runs(self, installation_id: int, repository: str) -> list[int]:
            """Fail for widgets; gadgets has one active run."""
            if repository == REPOSITORY:
                raise RuntimeError("listing refused")
            return [1]

        async def waiting(
            self,
            installation_id: int,
            repository: str,
            run_id: int,
            queued_before: datetime,
        ) -> list[ReviewJob]:
            """Gadgets' run has one waiting job."""
            return [other]

    github, batch = TwoRepositories(), FakeBatch()

    with pytest.raises(RuntimeError, match="acme/widgets: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [other.runner]


async def test_one_installations_failure_skips_no_other_installation() -> None:
    """An installation whose repositories cannot be listed still lets the next
    installation's jobs start, and the pass fails once every one was read."""
    other = ReviewJob("queued", 5151, "acme/gadgets", 78, LABELS)

    class TwoInstallations(FakeInstalled):
        """The App on two installations, the first of which lists nothing."""

        async def installations(self) -> list[int]:
            """Widgets' installation first, then gadgets'."""
            return [77, 78]

        async def repositories(self, installation_id: int) -> list[str]:
            """Fail for widgets' installation; gadgets' has one repository."""
            if installation_id == 77:
                raise RuntimeError("token refused")
            return ["acme/gadgets"]

        async def waiting(
            self,
            installation_id: int,
            repository: str,
            run_id: int,
            queued_before: datetime,
        ) -> list[ReviewJob]:
            """Gadgets has one waiting job."""
            return [other]

    github, batch = TwoInstallations(), FakeBatch()

    with pytest.raises(RuntimeError, match="installation 77: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [other.runner]


async def test_a_failed_runner_listing_still_starts_the_waiting_jobs() -> None:
    """Leftover runners are read apart from waiting jobs, so a refused runner list
    costs only the cleanup, and the pass reports it."""

    class RunnersRefused(FakeInstalled):
        """GitHub refuses the repository's runner list."""

        async def left_over(
            self, installation_id: int, repository: str
        ) -> list[ReviewJob]:
            """Refuse, as a 403 on the runner list would."""
            raise RuntimeError("runners refused")

    github, batch = RunnersRefused(waiting=(JOB,)), FakeBatch()

    with pytest.raises(RuntimeError, match="acme/widgets runners: RuntimeError"):
        await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [JOB.runner]


class Retaken(FakeInstalled):
    """A late delivery registers the name again as soon as the pass removes it."""

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Record the removal; the name stays taken."""
        return await FakeRunners.remove_unused(self, job)


@pytest.mark.parametrize(
    ("github", "batch"),
    [
        (
            FakeInstalled(waiting=(JOB,), held=(JOB.runner,)),
            FakeBatch(BatchJobExists(VM)),
        ),
        (Retaken(waiting=(JOB,), held=(JOB.runner,)), FakeBatch()),
    ],
    ids=["batch id taken", "name taken again"],
)
async def test_a_late_delivery_taking_the_job_back_is_left_to_the_next_pass(
    github: FakeInstalled, batch: FakeBatch
) -> None:
    """Between clearing a held name and launching, a late delivery can take the name
    or the Batch id; the pass starts nothing, raises nothing, and the next pass sees."""
    assert await relaunch_waiting(github, batch, SHAPE, NOW) == 0

    assert batch.requests == []


class Replaced(FakeInstalled):
    """A late delivery registers the freed name and creates its VM before the pass
    looks the Batch id up."""

    def __init__(self, batch: FakeBatch, **kwargs: Any) -> None:
        """*batch* is where the late delivery's VM appears."""
        super().__init__(**kwargs)
        self.batch = batch

    async def remove_unused(self, job: ReviewJob) -> bool:
        """Free the name, then let the late delivery register it and queue its VM."""
        removed = await super().remove_unused(job)
        await self.register(job)
        self.batch.states[job.runner] = QUEUED
        return removed


async def test_a_late_deliverys_new_vm_is_not_deleted_as_a_leftover() -> None:
    """The VM found after clearing a held name belongs to whoever holds the name now,
    so the pass leaves it and its runner to serve the job."""
    batch = FakeBatch()
    github = Replaced(batch, waiting=(JOB,), held=(JOB.runner,))

    assert await relaunch(JOB, github, batch, SHAPE) is False

    assert batch.deleted == []
    assert github.registered == [JOB.runner]


async def test_one_runs_refused_job_list_skips_no_other_run(app_key) -> None:
    """A run whose job list GitHub refuses still lets another run's waiting job start,
    and the pass fails once every run was read."""
    pem, _ = app_key
    later = replace(JOB, job_id=4270)
    estate = Estate(
        runs={
            "queued": [{"id": 1, "pull_requests": [{"number": 10}]}],
            "in_progress": [{"id": 4, "pull_requests": [{"number": 12}]}],
        },
        jobs={4: [_job(4270, "2026-11-24T09:50:00Z")]},
        states={4270: "queued"},
    )
    batch = FakeBatch()

    async with httpx.AsyncClient(transport=httpx.MockTransport(estate)) as client:
        github = GithubRunners(5772031, pem, client)
        with pytest.raises(RuntimeError, match="acme/widgets run 1: HTTPStatusError"):
            await relaunch_waiting(github, batch, SHAPE, NOW)

    assert [request.job_id for request in batch.requests] == [later.runner]


async def test_each_repository_in_a_pass_gets_a_token_for_itself(app_key) -> None:
    """One instance serves a pass over several repositories, so a token minted for
    one never carries another's calls."""
    pem, _ = app_key
    other = ReviewJob("queued", 5151, "acme/gadgets", 78, LABELS)
    tokens = iter(["ghs_widgets", "ghs_gadgets"])
    seen: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        """Mint a new token per request for one, and report every job queued."""
        seen.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": next(tokens)})
        return httpx.Response(200, json={"status": "queued"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        runners = GithubRunners(5772031, pem, client)
        for job in (JOB, other, JOB):
            assert await runners.still_queued(job) is True

    minted = [r for r in seen if r.url.path.endswith("/access_tokens")]
    assert [json.loads(r.content)["repositories"] for r in minted] == [
        ["widgets"],
        ["gadgets"],
    ]
    reads = [r for r in seen if "/actions/jobs/" in r.url.path]
    assert [(r.url.path.split("/")[3], r.headers["authorization"]) for r in reads] == [
        ("widgets", "Bearer ghs_widgets"),
        ("gadgets", "Bearer ghs_gadgets"),
        ("widgets", "Bearer ghs_widgets"),
    ]
