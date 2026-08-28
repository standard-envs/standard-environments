from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from importlib.metadata import version
from typing import Any

from harbor.models.task.config import TaskConfig


@lru_cache(maxsize=1)
def task_authoring_schema() -> dict[str, Any]:
    schema = TaskConfig.model_json_schema(mode="validation")
    encoded = json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()
    return {
        "harbor_version": version("harbor"),
        "schema_version": str(TaskConfig.model_fields["schema_version"].default),
        "schema_digest": f"sha256:{hashlib.sha256(encoded).hexdigest()}",
        "root": schema,
    }
