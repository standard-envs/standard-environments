from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from typing import Any

from harbor.models.task.config import TaskConfig


@lru_cache(maxsize=1)
def task_authoring_schema() -> dict[str, Any]:
    schema = TaskConfig.model_json_schema(mode="validation")
    encoded = json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()
    return {
        "harbor_version": "0.21.0",
        "schema_version": "1.4",
        "schema_digest": f"sha256:{hashlib.sha256(encoded).hexdigest()}",
        "root": schema,
    }
