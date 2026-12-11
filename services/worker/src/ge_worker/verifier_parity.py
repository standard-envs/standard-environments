"""Refuse to run paid jobs against a verifier that cannot honour our selectors.

Job 3990fc52 is the whole argument. The API accepted `REWARDKIT_JUDGE=agy`
because `JOB_ENV_SELECTOR_VALUES` says `agy` is a judge; the verifier image in
front of it carried a RewardKit that had never heard of `agy`, so the judge fell
through to litellm and the run died at grading time with `LLM Provider NOT
provided ... model=agy`. Every token spent producing the trajectory was spent
before anything checked whether the thing that would grade it could.

Nothing was broken in a way either side could see. The host was right about what
it accepts, the image was right about what it contains, and neither had ever
been asked the same question. So the image now answers it in a label
(`images/verifier/Dockerfile`, tag 0.4.0+) and this module asks at startup.

**Labels, not a running container.** `docker image inspect` reads them without
starting anything. A check that had to run the verifier to find out whether the
verifier was right would be its own small paid run, and would fail for reasons
of its own.

**Enforcement follows the image, not a flag** (principal's standing intuition
5: build the switch, not the migration). An image carrying parity labels is
checked and a mismatch refuses the start. An image carrying none is from before
the labels existed -- 0.3.0 is still what everything runs -- so it gets a loud
report and the worker starts, because bricking the fleet on the day this lands
is not a safety property. The day the controller points the platform at a
labelled image, enforcement turns itself on and there is no flag anyone can
forget to flip.

**Unreadable is not the same as wrong.** No docker on PATH, or the image not
pulled yet, is the ordinary state of a CI box and a fresh checkout. That is
reported at ERROR and does not refuse: refusing there would make the parity
check the most common cause of a worker not starting, which is how a safety
check gets deleted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
from dataclasses import dataclass

from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_VALUES

logger = logging.getLogger("ge_worker.verifier_parity")

#: Label namespace written by `images/verifier/Dockerfile`.
LABEL_PREFIX = "com.generalenvironments.verifier"
JUDGES_LABEL = f"{LABEL_PREFIX}.judges"
COMMIT_LABEL = f"{LABEL_PREFIX}.rewardkit-commit"
VERSION_LABEL = f"{LABEL_PREFIX}.image-version"

#: Long enough for a cold daemon, short enough that a wedged docker does not
#: hold the worker's start open indefinitely.
INSPECT_TIMEOUT_SECONDS = 20.0


class VerifierParityError(RuntimeError):
    """The configured verifier cannot honour a selector the platform accepts."""


@dataclass(frozen=True)
class VerifierManifest:
    """What a verifier image says about itself, as read from its labels."""

    #: Sorted judge names the image's RewardKit registers. Empty means the
    #: image predates the labels, which is a different state from "no judges".
    judges: tuple[str, ...]
    rewardkit_commit: str | None
    image_version: str | None

    @property
    def labelled(self) -> bool:
        """Whether this image carries the parity contract at all."""
        return bool(self.judges)


def expected_judges() -> tuple[str, ...]:
    """The judges the API accepts from a user, sorted.

    The allowlist rather than any list of CLIs: it is what a submitted job is
    validated against, so it is the set the verifier has to be able to honour.
    """
    return tuple(sorted(JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]))


def parse_manifest(labels: dict[str, str] | None) -> VerifierManifest:
    """Read the parity labels off an inspected image."""
    labels = labels or {}
    raw = labels.get(JUDGES_LABEL, "")
    judges = tuple(sorted(part for part in (p.strip() for p in raw.split(",")) if part))
    return VerifierManifest(
        judges=judges,
        rewardkit_commit=(labels.get(COMMIT_LABEL) or None),
        image_version=(labels.get(VERSION_LABEL) or None),
    )


def parity_failure(manifest: VerifierManifest, reference: str) -> str | None:
    """The refusal message, or `None` when this image may be used.

    Equality in both directions. A judge the API accepts and the image cannot
    run is 3990fc52. A judge the image registers that the API refuses is a
    capability nobody can reach -- harmless in itself, and the exact shape of
    the drift that hid the first one, so it is reported rather than tolerated.
    """
    if not manifest.labelled:
        return None
    expected = expected_judges()
    if manifest.judges == expected:
        return None
    missing = [judge for judge in expected if judge not in manifest.judges]
    extra = [judge for judge in manifest.judges if judge not in expected]
    detail = []
    if missing:
        detail.append(
            f"accepts {missing} which {reference} cannot run -- a job using one "
            "would burn a full trajectory and then fail at grading"
        )
    if extra:
        detail.append(f"{reference} registers {extra} which the platform refuses")
    return (
        f"verifier parity: image {reference} judges={list(manifest.judges)} "
        f"host judges={list(expected)}; " + "; ".join(detail)
    )


async def inspect_labels(reference: str) -> tuple[dict[str, str] | None, str | None]:
    """`(labels, reason_unreadable)` for one image reference.

    Never raises for a missing docker or a missing image: both are states a
    perfectly healthy checkout is in, and neither is evidence about parity.
    """
    if shutil.which("docker") is None:
        return None, "docker is not on PATH"
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "image",
            "inspect",
            reference,
            "--format",
            "{{json .Config.Labels}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=INSPECT_TIMEOUT_SECONDS
        )
    except TimeoutError:
        # Reap the wedged inspect; a timed-out child left running is a leak
        # against a hung daemon (Devin, PR 102).
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return (
            None,
            f"docker image inspect timed out after {INSPECT_TIMEOUT_SECONDS:.0f}s",
        )
    except OSError as exc:
        return None, f"could not run docker: {exc}"

    if process.returncode != 0:
        message = stderr.decode(errors="replace").strip().splitlines()
        return None, message[-1] if message else f"docker exited {process.returncode}"

    try:
        parsed = json.loads(stdout.decode(errors="replace").strip() or "null")
    except json.JSONDecodeError as exc:
        return None, f"docker returned unparseable labels: {exc}"
    if parsed is None:
        return {}, None
    if not isinstance(parsed, dict):
        return None, f"docker returned {type(parsed).__name__} labels, expected object"
    return {str(k): str(v) for k, v in parsed.items()}, None


async def assert_verifier_parity(reference: str) -> VerifierManifest | None:
    """Startup gate. Raises `VerifierParityError` on a labelled mismatch.

    Returns the manifest when one was readable, `None` when it was not.
    """
    labels, unreadable = await inspect_labels(reference)
    if unreadable is not None:
        # inspect_labels: unreadable is a healthy host's state, not an alerting ERROR.
        logger.warning(
            "verifier parity unchecked for %s: %s; a judge the platform accepts "
            "may not exist in the image that will grade the run",
            reference,
            unreadable,
        )
        return None

    manifest = parse_manifest(labels)
    if not manifest.labelled:
        logger.error(
            "verifier %s carries no parity labels (pre-0.4.0); its judge registry "
            "is unverifiable and %s is what the platform will accept",
            reference,
            list(expected_judges()),
        )
        return manifest

    failure = parity_failure(manifest, reference)
    if failure is not None:
        raise VerifierParityError(failure)

    logger.info(
        "verifier parity ok: %s judges=%s rewardkit=%s",
        reference,
        list(manifest.judges),
        manifest.rewardkit_commit,
    )
    return manifest


__all__ = [
    "COMMIT_LABEL",
    "JUDGES_LABEL",
    "VERSION_LABEL",
    "VerifierManifest",
    "VerifierParityError",
    "assert_verifier_parity",
    "expected_judges",
    "inspect_labels",
    "parity_failure",
    "parse_manifest",
]
