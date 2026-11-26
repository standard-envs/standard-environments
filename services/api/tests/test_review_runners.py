"""A queued review job starts exactly one runner VM, its end deletes that VM, and
nothing else starts any; deliveries have GitHub's `workflow_job` shape and signature."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import typing
from collections.abc import Sequence
from dataclasses import replace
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

    def __init__(
        self, error: Exception | None = None, *, refused_deletes: int = 0
    ) -> None:
        """*error* fails every create; the first *refused_deletes* deletes fail."""
        self.requests: list[BatchJobRequest] = []
        self.deleted: list[str] = []
        self.error = error
        self.refused_deletes = refused_deletes
        #: A job id held in a state other than `RUNNING`: set by a test, or by a delete.
        self.states: dict[str, str] = {}
        #: The runners' Batch jobs a list returns until they are deleted.
        self.pool: list[BatchJobView] = []
        self.lists: list[tuple[str, list[str]]] = []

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
        """Record the job deleted and report it `DELETION_IN_PROGRESS` from then on, as
        Batch does, or fail while refused deletes remain."""
        if self.refused_deletes:
            self.refused_deletes -= 1
            raise RuntimeError(f"Batch refused to delete {name}")
        self.deleted.append(name)
        self.states[name.rsplit("/", 1)[1]] = DELETION_IN_PROGRESS

    async def list_jobs(
        self, label_filter: str, *, regions: Sequence[str]
    ) -> list[BatchJobView]:
        """Record the filter and regions asked for, and return the pool's jobs that are
        not deleted."""
        self.lists.append((label_filter, list(regions)))
        return [vm for vm in self.pool if vm.name not in self.deleted]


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
    # The relaunch pass matches each VM to the installation whose runners it reads.
    assert request.labels == {"ge-purpose": "review-runner", "ge-installation": "77"}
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


async def test_a_job_github_does_not_list_is_not_waiting(app_key) -> None:
    """GitHub's 404 names no job this installation sees, so nothing launches for it."""
    pem, _ = app_key
    seen: list[httpx.Request] = []
    batch = FakeBatch()

    def github(request: httpx.Request) -> httpx.Response:
        """Answer the token call, then 404 on the job read and on anything else."""
        seen.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_fixture"})
        return httpx.Response(404, json={"message": "Not Found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        runners = GithubRunners(5772031, pem, client)
        assert await runners.still_queued(JOB) is False
        assert await launch(JOB, runners, batch, SHAPE) is False

    assert not [r for r in seen if r.url.path.endswith("/generate-jitconfig")]
    assert batch.requests == []


async def test_a_404_minting_the_installation_token_still_raises(app_key) -> None:
    """Only the job read's 404 means the job is gone, not a refused token mint."""
    pem, _ = app_key

    def github(request: httpx.Request) -> httpx.Response:
        """Refuse the token mint with 404, so the job is never read."""
        return httpx.Response(404, json={"message": "Not Found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await GithubRunners(5772031, pem, client).still_queued(JOB)


@pytest.mark.parametrize("status", [403, 500, 502])
async def test_another_github_error_on_the_job_read_still_raises(
    app_key, status: int
) -> None:
    """Only a 404 means the job is gone; a refusal or outage fails the delivery."""
    pem, _ = app_key

    def github(request: httpx.Request) -> httpx.Response:
        """Answer the token call, then fail the job read with *status*."""
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_fixture"})
        return httpx.Response(status, json={"message": "refused"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await GithubRunners(5772031, pem, client).still_queued(JOB)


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
