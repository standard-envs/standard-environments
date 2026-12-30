"""HTTP transports, Git helpers, and Cloud Run PATCH builder for sandbox-base."""

from __future__ import annotations

import ast
import base64
import copy
import hashlib
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts import hosted_build_record

Record = dict[str, Any]
REPO_ROOT = Path(__file__).resolve().parents[1]
HOSTED_REPOSITORY_DEFAULT = "standard-envs/standard-environments-cloud"
STATE_OBJECT = "sandbox-base/state.json"
DEPLOYER_STATE_OBJECT = "sandbox-base/deployer.json"
INPUT_OBJECT = "sandbox-base/input"
SCHEMA_VERSION = 1
DEFAULT_TIMEOUT_SECONDS = 7200.0
SHELL_DIGEST_PATH = "sandbox_image/shell.digest"
REQUIRED_HOSTED_SCRIPTS = (
    "scripts/bake_sandbox_base.py",
    "scripts/sandbox_bake_inputs.py",
    "scripts/sandbox_bake_job.py",
)
TARGET_KEYS = (
    "release_id",
    "run_number",
    "public_sha",
    "private_sha",
    "private_repository",
    "control_plane",
)
INPUT_KEYS = ("recipe_tree", "shell_digest", "ca_key_version", "baker_version")
WRITABLE_JOB_KEYS = (
    "name",
    "labels",
    "annotations",
    "client",
    "clientVersion",
    "launchStage",
    "binaryAuthorization",
    "template",
    "etag",
)
SHELL_REF_RE = re.compile(
    r"ghcr\.io/standard-envs/se-sandbox-shell@sha256:[0-9a-f]{64}"
)
CONTROL_PLANE_REF_RE = re.compile(
    r"[a-z0-9-]+-docker\.pkg\.dev/[^@\s]+/control-plane@sha256:[0-9a-f]{64}"
)
_IMAGE_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_IMAGE_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
SHA40_RE = re.compile(r"[0-9a-f]{40}")
RELEASE_ID_RE = re.compile(r"[1-9][0-9]*-[1-9][0-9]*")
# Cloud Run Jobs v2 requires len(job_name) + len(startExecutionToken) < 63.
START_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,62}")
DURATION_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)s")
_REDACT = (
    (re.compile(r"(Bearer\s+)[^\s\"']+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"ya29\.[A-Za-z0-9._-]+"), "[REDACTED]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]+"), "[REDACTED]"),
    (
        re.compile(r"((?:X-Goog-Signature|Signature|access_token|token)=)[^&\s\"']+"),
        r"\1[REDACTED]",
    ),
)


class DispatchError(RuntimeError):
    """Sanitized failure raised during sandbox-base dispatch or recovery."""


class PreconditionFailedError(DispatchError):
    """Raised when a GCS generation-matched state write loses a race."""


class HttpStatusError(DispatchError):
    """Raised when a Google REST API returns a non-2xx HTTP status."""

    def __init__(self, status: int, detail: str) -> None:
        """Store the HTTP status code and redacted error detail."""
        super().__init__(f"HTTP {status}: {redact(detail)}")
        self.status = status


@dataclass(frozen=True)
class StateRecord:
    """One generation-tagged JSON object, with generation zero for a missing object."""

    data: Record | None
    generation: int


@dataclass(frozen=True)
class DispatchContext:
    """Shared GCP, bucket, and repository coordinates for one invocation."""

    project: str
    zone: str
    instance: str
    bucket: str
    repo_root: Path = REPO_ROOT


@dataclass(frozen=True)
class DispatchResult:
    """Structured outcome emitted to workflow outputs and step summary."""

    outcome: str
    reason: str
    needs_checkout: bool = False
    target: Record | None = None
    dispatch_id: str = ""
    operation: str = ""
    input_generation: int = 0
    exit_code: int = 0


def redact(text: str) -> str:
    """Scrub bearer tokens, GitHub tokens, and signed query values."""
    for pat, repl in _REDACT:
        text = pat.sub(repl, text)
    return text


class GcpHttp:
    """Stdlib HTTP transport for GCS, Cloud Run, Compute and Artifact Registry."""

    def __init__(
        self,
        token: str,
        *,
        storage_url: str = "https://storage.googleapis.com",
        run_url: str = "https://run.googleapis.com",
        compute_url: str = "https://compute.googleapis.com",
    ) -> None:
        """Bind the OAuth bearer token and optional test base URLs."""
        self._tok = token
        self._st = storage_url.rstrip("/")
        self._run = run_url.rstrip("/")
        self._cmp = compute_url.rstrip("/")

    def _req(
        self, method: str, url: str, body: bytes | None = None, *, accept: str = ""
    ) -> tuple[dict[str, str], bytes]:
        """Send one authenticated HTTP request and map errors cleanly."""
        hdrs = {"Authorization": f"Bearer {self._tok}"}
        if accept:
            hdrs["Accept"] = accept
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            if exc.code == 412:
                raise PreconditionFailedError(redact(raw)) from None
            raise HttpStatusError(exc.code, raw) from None
        except urllib.error.URLError as exc:
            raise DispatchError(f"network error: {redact(str(exc.reason))}") from None

    def _json(self, method: str, url: str, body: bytes | None = None) -> Record:
        """Send one JSON request and return the parsed response dict."""
        return dict(json.loads(self._req(method, url, body)[1].decode("utf-8")))

    def read_state(self, bucket: str) -> StateRecord:
        """Read sandbox-base/state.json and its x-goog-generation header."""
        return self._read(bucket, STATE_OBJECT)

    def read_deployer_state(self, bucket: str) -> StateRecord:
        """Read the dispatch record that the baker cannot write."""
        return self._read(bucket, DEPLOYER_STATE_OBJECT)

    def _read(self, bucket: str, key: str) -> StateRecord:
        """Bind a JSON snapshot and generation to the same media response."""
        obj = urllib.parse.quote(key, safe="")
        url = f"{self._st}/storage/v1/b/{bucket}/o/{obj}?alt=media"
        try:
            hdrs, raw = self._req("GET", url)
        except HttpStatusError as exc:
            if exc.status == 404:
                return StateRecord(None, 0)
            raise
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
            raise DispatchError("unknown bake state schema")
        return StateRecord(data, int(hdrs["x-goog-generation"]))

    def write_state(self, bucket: str, state: Record, generation: int) -> int:
        """Upload state.json guarded by ifGenerationMatch."""
        return self._write(bucket, STATE_OBJECT, state, generation)

    def write_deployer_state(self, bucket: str, state: Record, generation: int) -> int:
        """Commit deployer decisions outside the controller's writable journal."""
        return self._write(bucket, DEPLOYER_STATE_OBJECT, state, generation)

    def _write(self, bucket: str, key: str, state: Record, generation: int) -> int:
        """Create or replace a single observed generation."""
        raw = json.dumps(state, separators=(",", ":")).encode()
        return self._upload(bucket, key, raw, ifGenerationMatch=generation)

    def upload_input(self, bucket: str, payload: bytes) -> int:
        """Upload prepared archive JSON to sandbox-base/input."""
        return self._upload(bucket, INPUT_OBJECT, payload)

    def _upload(self, bucket: str, key: str, payload: bytes, **params: int) -> int:
        """Read the generation GCS assigned to the uploaded bytes."""
        q = urllib.parse.urlencode({"uploadType": "media", "name": key, **params})
        url = f"{self._st}/upload/storage/v1/b/{bucket}/o?{q}"
        return int(self._json("POST", url, payload)["generation"])

    def get_vm_metadata(self, project: str, zone: str, instance: str) -> dict[str, str]:
        """Return instance metadata items as a dict."""
        path = f"projects/{project}/zones/{zone}/instances/{instance}?fields=metadata"
        data = self._json("GET", f"{self._cmp}/compute/v1/{path}")
        items = data.get("metadata", {}).get("items", [])
        return {
            str(i["key"]): str(i.get("value", ""))
            for i in items
            if isinstance(i, dict) and "key" in i
        }

    def get_job(self, project: str, region: str, job: str) -> Record:
        """GET one Cloud Run v2 Job resource."""
        url = f"{self._run}/v2/projects/{project}/locations/{region}/jobs/{job}"
        return self._json("GET", url)

    def patch_job(self, project: str, region: str, job: str, body: Record) -> Record:
        """PATCH one Cloud Run v2 Job resource to update and start execution."""
        url = f"{self._run}/v2/projects/{project}/locations/{region}/jobs/{job}"
        return self._json(
            "PATCH", url, json.dumps(body, separators=(",", ":")).encode()
        )

    def get_execution(
        self, project: str, region: str, job: str, execution: str
    ) -> Record:
        """GET one Cloud Run v2 Execution, normalizing short or full names."""
        short = execution.rsplit("/", 1)[-1]
        if not re.fullmatch(r"[a-z0-9-]+", short):
            raise DispatchError("invalid execution name")
        base = f"{self._run}/v2/projects/{project}/locations/{region}/jobs/{job}"
        return self._json("GET", f"{base}/executions/{short}")

    def matches_execution_image(self, pinned: str, reported: object) -> bool:
        """Match an execution image to the pinned index's linux/amd64 child."""
        if not (
            isinstance(reported, str)
            and CONTROL_PLANE_REF_RE.fullmatch(reported)
            and CONTROL_PLANE_REF_RE.fullmatch(pinned)
        ):
            return False
        repository, digest = pinned.split("@")
        actual_repo, actual_digest = reported.split("@")
        if actual_repo != repository:
            return False
        host, path = repository.split("/", 1)
        path = urllib.parse.quote(path, safe="/")
        url = f"https://{host}/v2/{path}/manifests/{digest}"
        try:
            _, body = self._req("GET", url, accept=", ".join(_IMAGE_INDEX_TYPES))
            if f"sha256:{hashlib.sha256(body).hexdigest()}" != digest:
                return False
            index = json.loads(body)
        except (DispatchError, OSError, ValueError, http.client.HTTPException):
            return False
        if (
            not isinstance(index, dict)
            or index.get("mediaType") not in _IMAGE_INDEX_TYPES
        ):
            return False
        manifests = index.get("manifests")
        if not isinstance(manifests, list):
            return False
        matches = [
            entry
            for entry in manifests
            if isinstance(entry, dict)
            and isinstance(platform := entry.get("platform"), dict)
            and platform.get("os") == "linux"
            and platform.get("architecture") == "amd64"
        ]
        return (
            len(matches) == 1
            and matches[0].get("digest") == actual_digest
            and matches[0].get("mediaType") in _IMAGE_MANIFEST_TYPES
        )


class ScriptReleaseHistory:
    """Invoke infra/main-vm/last-release.sh for production release history."""

    def __init__(self, repo_root: Path = REPO_ROOT) -> None:
        """Bind the checkout holding infra/main-vm/last-release.sh."""
        self._script = str(repo_root / "infra" / "main-vm" / "last-release.sh")

    def _pair(self, sha_mode: str, pay_mode: str) -> tuple[str, Record]:
        """Read one (sha, payload) pair from last-release.sh."""
        sha = subprocess.check_output([self._script, sha_mode], text=True).strip()
        raw = subprocess.check_output([self._script, pay_mode], text=True).strip()
        parsed = json.loads(raw) if raw else {}
        return sha, parsed if isinstance(parsed, dict) else {}

    def latest_success(self) -> tuple[str, Record]:
        """Return the latest successful main-vm-release SHA and payload."""
        return self._pair("sha", "last-payload")

    def newest_attempt(self) -> tuple[str, Record]:
        """Return the newest main-vm-release attempt SHA and payload."""
        return self._pair("newest-sha", "newest-payload")

    def verify_release(self, release_id: str) -> Record | None:
        """Reconstruct a paired Build payload from public GitHub Actions provenance."""
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        hosted = os.environ.get("HOSTED_REPOSITORY", HOSTED_REPOSITORY_DEFAULT)
        if not repo or not hosted:
            return None
        try:
            return hosted_build_record.verified_public_build(repo, hosted, release_id)
        except hosted_build_record._HISTORY_ERRORS:
            return None


def _git_bytes(repo: Path, *args: str) -> bytes:
    """Keep the caller’s Git environment out of the selected checkout."""
    keep = ("GIT_EXEC_PATH", "GIT_CONFIG_NOSYSTEM")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in keep}
    return subprocess.check_output(["git", "-C", str(repo), *args], env=env)


def read_shell_digest(repo_root: Path, public_sha: str) -> str:
    """Read and validate sandbox_image/shell.digest at *public_sha*."""
    ref = _git_bytes(repo_root, "show", f"{public_sha}:{SHELL_DIGEST_PATH}").decode()
    ref = ref.strip()
    if not SHELL_REF_RE.fullmatch(ref):
        raise DispatchError(f"invalid shell digest at {public_sha}")
    return ref


def hosted_controller_present(hosted_root: Path, private_sha: str) -> bool:
    """Return True when *private_sha* contains all three bake controller scripts."""
    args = ("ls-tree", "-r", "--name-only", "-z", private_sha, "--")
    raw = _git_bytes(hosted_root, *args, *REQUIRED_HOSTED_SCRIPTS)
    found = set(raw.decode("utf-8").split("\0"))
    return all(p in found for p in REQUIRED_HOSTED_SCRIPTS)


def read_baker_version(hosted_root: Path, private_sha: str) -> int:
    """Parse BAKE_FINGERPRINT_VERSION statically from sandbox_bake_inputs.py."""
    path = f"{private_sha}:scripts/sandbox_bake_inputs.py"
    src = _git_bytes(hosted_root, "show", path).decode("utf-8")
    for node in ast.parse(src).body:
        val = getattr(node, "value", None)
        if not (isinstance(val, ast.Constant) and type(val.value) is int):
            continue
        if isinstance(node, ast.Assign):
            targets: list[Any] = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(
            isinstance(t, ast.Name) and t.id == "BAKE_FINGERPRINT_VERSION"
            for t in targets
        ):
            return val.value
    raise DispatchError("BAKE_FINGERPRINT_VERSION missing from sandbox_bake_inputs.py")


def prepare_hosted_input(
    hosted_root: Path,
    private_sha: str,
    public_sha: str,
    expected_tree: str | None = None,
) -> tuple[str, bytes]:
    """Export git archive and listing hash matching sandbox_bake_inputs.prepare."""
    spec = f"{private_sha}:sandbox_image"
    tree = _git_bytes(hosted_root, "rev-parse", spec).decode("utf-8").strip()
    if not SHA40_RE.fullmatch(tree):
        raise DispatchError("invalid sandbox_image tree id")
    if expected_tree and tree != expected_tree:
        raise DispatchError(f"sandbox_recipe_tree mismatch: {expected_tree} != {tree}")
    entries = _git_bytes(hosted_root, "ls-tree", "-r", "-z", spec)
    if not entries:
        raise DispatchError(f"empty sandbox_image tree at {private_sha}")
    archive = _git_bytes(hosted_root, "archive", spec)
    body = {
        "private_sha": private_sha,
        "public_sha": public_sha,
        "recipe_tree": tree,
        "recipe_entries_sha256": hashlib.sha256(entries).hexdigest(),
        "archive": base64.b64encode(archive).decode("ascii"),
    }
    return tree, json.dumps(body, separators=(",", ":")).encode("utf-8")


def job_ca_key_version(job: Record) -> str:
    """Read GE_SANDBOX_SSH_CA_KEY from the Cloud Run job's container env."""
    c = job.get("template", {}).get("template", {}).get("containers", [])
    for e in c[0].get("env", []) if c else []:
        if e.get("name") == "GE_SANDBOX_SSH_CA_KEY" and e.get("value"):
            return str(e["value"])
    raise DispatchError("Cloud Run job container lacks GE_SANDBOX_SSH_CA_KEY")


def build_patch_body(
    job: Record, *, image: str, dispatch_id: str, start_token: str
) -> Record:
    """Build a Cloud Run Jobs v2 PATCH body omitting output fields and run token."""
    if not CONTROL_PLANE_REF_RE.fullmatch(image):
        raise DispatchError("control_plane is not a valid Artifact Registry digest")
    if not START_TOKEN_RE.fullmatch(start_token):
        raise DispatchError("startExecutionToken must be 1..62 safe characters")
    if not job.get("name") or not job.get("etag"):
        raise DispatchError("Cloud Run job GET response missing name or etag")
    short_job = str(job["name"]).rsplit("/", 1)[-1]
    if len(short_job) + len(start_token) >= 63:
        raise DispatchError(
            "job name plus startExecutionToken must be fewer than 63 characters"
        )
    body = {k: copy.deepcopy(job[k]) for k in WRITABLE_JOB_KEYS if k in job}
    c = body.get("template", {}).get("template", {}).get("containers", [])
    if not c:
        raise DispatchError("Cloud Run job template has no container")
    c[0]["image"] = image
    c[0]["args"] = [dispatch_id]
    body["startExecutionToken"] = start_token
    return body
