"""Platform builds the `ge` repository's cleanup policy deletes by age; one file feeds
both that Terraform policy and the publisher's refusal of task images under them."""

from __future__ import annotations

import json
from pathlib import Path

RUNNER_PACKAGES: tuple[str, ...] = tuple(
    json.loads(Path(__file__).with_name("registry_cleanup.json").read_text())[
        "runner_packages"
    ]
)
