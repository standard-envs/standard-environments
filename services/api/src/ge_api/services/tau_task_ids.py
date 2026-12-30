"""Dev source_task_id spellings for the tau2 and tau3 trajectory tasks."""

import hashlib
import re

# The generator's slug_of: lowercase, non-alphanumerics to dashes, and a sha1
# suffix of the raw task id once the slug passes 96 characters.
_SLUG_LIMIT = 96
_SLUG_PREFIX = 86
_HASH_LENGTH = 8


def tau_task_id(joined: str) -> str | None:
    """Spell one joined task id and domain the way Dev names the task."""
    task_id, separator, domain = joined.rpartition("|")
    if not separator or domain not in {"airline", "retail", "telecom"}:
        return None
    slug = re.sub(r"[^a-z0-9]+", "-", f"{domain}-{task_id}".lower()).strip("-")
    if len(slug) > _SLUG_LIMIT:
        digest = hashlib.sha1(task_id.encode()).hexdigest()[:_HASH_LENGTH]
        slug = slug[:_SLUG_PREFIX].rstrip("-") + "-" + digest
    return slug
