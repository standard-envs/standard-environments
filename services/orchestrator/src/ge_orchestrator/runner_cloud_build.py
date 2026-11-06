"""Trusted Cloud Build REST and generation-fenced staging storage."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import google.auth
from google.api_core.exceptions import NotFound, PreconditionFailed
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage

from ge_core.config import RunnerCloudBuildSettings
from ge_core.file_digest import sha256_file
from ge_core.gcp_batch.credentials import worker_credentials

from .runner_build_identity import parse_build_tag


def controller_credentials(config: RunnerCloudBuildSettings | None) -> Any:
    """Refresh controller impersonation from host identity, or retain existing ADC."""
    if config is not None and config.controller_service_account:
        return worker_credentials(config.controller_service_account)
    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    return credentials


class BuildIntentConflict(RuntimeError):
    """A generation-fenced writer lost its compare-and-swap."""


class BuildRejected(RuntimeError):
    """The create endpoint definitively refused to accept this build request."""


@dataclass(frozen=True)
class BuildIntent:
    """A durable submission checkpoint and its optimistic storage generation."""

    data: dict[str, Any]
    generation: int


class GoogleCloudBuild:
    """Controller credentials never enter source archives or managed build steps."""

    def __init__(self, config: RunnerCloudBuildSettings) -> None:
        """Use controller ADC and explicitly configured project, region and bucket."""
        credentials = controller_credentials(config)
        self.config = config
        self.session = AuthorizedSession(credentials, refresh_timeout=20)
        self.storage = storage.Client(project=config.project, credentials=credentials)
        self.bucket = self.storage.bucket(config.source_bucket)
        self.url = (
            "https://cloudbuild.googleapis.com/v1/projects/"
            + config.project
            + "/locations/"
            + config.location
            + "/builds"
        )

    async def request(
        self, method: str, suffix: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        """Bound REST calls and distinguish definite create refusal from uncertainty."""

        def execute() -> dict[str, Any]:
            """Read structured API data without accepting redirected controller auth."""
            response = self.session.request(
                method, self.url + suffix, timeout=20, allow_redirects=False, **kwargs
            )
            if response.status_code != 200:
                if (
                    method == "POST"
                    and not suffix
                    and 400 <= response.status_code < 500
                    and response.status_code not in (408, 429, 499)
                ):
                    raise BuildRejected("Cloud Build API rejected the build request")
                raise RuntimeError("Cloud Build API request failed")
            result = response.json()
            if not isinstance(result, dict):
                raise RuntimeError("Cloud Build API returned invalid data")
            return result

        return await asyncio.to_thread(execute)

    async def load_intent(self, name: str) -> BuildIntent | None:
        """Read intent bytes from exactly the observed storage generation."""

        def execute() -> BuildIntent | None:
            """A deleted or concurrently replaced checkpoint cannot become another
            intent."""
            blob = self.bucket.blob(name)
            try:
                blob.reload(timeout=20, retry=None)
                value = json.loads(
                    blob.download_as_bytes(
                        if_generation_match=blob.generation, timeout=20, retry=None
                    )
                )
            except NotFound:
                return None
            if not isinstance(value, dict):
                raise RuntimeError("runner build intent is invalid")
            return BuildIntent(value, int(blob.generation))

        return await asyncio.to_thread(execute)

    async def save_intent(
        self, name: str, data: dict[str, Any], generation: int
    ) -> BuildIntent:
        """Claim or advance an intent atomically before any non-idempotent POST."""

        def execute() -> BuildIntent:
            """Conflicting workers re-read the durable owner rather than submit
            twice."""
            blob = self.bucket.blob(name)
            try:
                blob.upload_from_string(
                    json.dumps(data, sort_keys=True),
                    content_type="application/json",
                    if_generation_match=generation,
                    timeout=20,
                    retry=None,
                )
            except PreconditionFailed as exc:
                raise BuildIntentConflict(
                    "runner build intent changed concurrently"
                ) from exc
            return BuildIntent(data, int(blob.generation))

        return await asyncio.to_thread(execute)

    async def upload_source(self, name: str, archive: Path) -> str:
        """Never overwrite an accepted build's exact source generation."""
        digest, _ = await asyncio.to_thread(sha256_file, archive)

        def execute() -> str:
            """A retried upload reuses only byte-identical controller-generated
            input."""
            blob = self.bucket.blob(name)
            blob.metadata = {"sha256": digest}
            try:
                blob.upload_from_filename(
                    str(archive),
                    content_type="application/gzip",
                    if_generation_match=0,
                    timeout=20,
                    retry=None,
                )
            except PreconditionFailed:
                blob.reload(timeout=20, retry=None)
                if (blob.metadata or {}).get("sha256") != digest:
                    raise RuntimeError("runner source generation differs") from None
            return str(blob.generation)

        return await asyncio.to_thread(execute)

    async def save_notice(self, notice: dict[str, str]) -> None:
        """Persist only provider identity and status before acknowledging a notice."""
        identity = parse_build_tag(notice["tag"])
        if identity is None:
            return
        invocation, sequence = identity
        intent = await self.load_intent(f"runner-builds/{invocation}/intent.json")
        if intent is None:
            return
        data = intent.data
        if (
            data.get("project") != self.config.project
            or data.get("location") != self.config.location
            or data.get("tag") != notice["tag"]
            or data.get("sequence") != sequence
            or data.get("phase") not in {"submitting", "accepted"}
            or data.get("build_id", notice["build_id"]) != notice["build_id"]
        ):
            return
        name = (
            f"runner-builds/{invocation}/events/{sequence}/"
            f"{notice['build_id']}/{notice['status']}.json"
        )

        def execute() -> None:
            """A repeated delivery cannot overwrite the first durable hint."""
            with suppress(PreconditionFailed):
                self.bucket.blob(name).upload_from_string(
                    json.dumps(notice, sort_keys=True),
                    content_type="application/json",
                    if_generation_match=0,
                    timeout=20,
                    retry=None,
                )

        await asyncio.to_thread(execute)

    async def delete_source(self, name: str, generation: str) -> None:
        """Cleanup cannot remove a replacement object or another attempt's source."""

        def execute() -> None:
            """Delete only the immutable generation named by the accepted build."""
            with suppress(NotFound):
                self.bucket.blob(name, generation=int(generation)).delete(
                    if_generation_match=int(generation), timeout=20, retry=None
                )

        await asyncio.to_thread(execute)

    async def create(self, config: dict[str, Any]) -> dict[str, Any]:
        """Submit once; callers must checkpoint intent before this non-idempotent
        API."""
        operation = await self.request(
            "POST", json=config, params={"projectId": self.config.project}
        )
        build = operation.get("metadata", {}).get("build")
        if not isinstance(build, dict) or not build.get("id"):
            raise RuntimeError("Cloud Build submission acknowledgement has no build ID")
        return build

    async def find(self, tag: str) -> list[dict[str, Any]]:
        """Reconcile an uncertain POST by trusted tag, with bounded pagination."""
        found: list[dict[str, Any]] = []
        params = {
            "projectId": self.config.project,
            "filter": 'tags="' + tag + '"',
            "pageSize": "100",
        }
        for _ in range(20):
            result = await self.request("GET", params=params)
            found.extend(result.get("builds", []))
            if not result.get("nextPageToken"):
                return found
            params["pageToken"] = result["nextPageToken"]
        raise RuntimeError("runner build lookup exceeded its page bound")

    async def get(self, build_id: str) -> dict[str, Any]:
        """The Cloud Build service owns final status and image digest results."""
        return await self.request("GET", "/" + build_id)

    async def cancel(self, build_id: str) -> None:
        """Cancel the exact accepted job, never a mutable tag or another invocation."""
        await self.request("POST", "/" + build_id + ":cancel", json={})

    async def close(self) -> None:
        """Release controller transport resources after the activity attempt."""
        await asyncio.to_thread(self.session.close)
        await asyncio.to_thread(self.storage.close)
