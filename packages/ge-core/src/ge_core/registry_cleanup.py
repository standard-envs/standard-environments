"""Platform builds the `ge` repository's cleanup policy deletes by age; one file feeds
both that Terraform policy and the publisher's refusal of task images under them."""

from __future__ import annotations

import json
from importlib.resources import files

_POLICY = json.loads(files("ge_core").joinpath("registry_cleanup.json").read_text())
#: The Artifact Registry repository the policy lives on (`infra/gcpbatch`).
REPOSITORY: str = _POLICY["repository"]
RUNNER_PACKAGES: tuple[str, ...] = tuple(_POLICY["runner_packages"])
