"""Store direct-provider model lists under their credential IDs."""

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ge_core.cli_listing import LISTING_ROWS
from ge_core.models.model_providers import MODEL_PROVIDERS

revision: str = "f2a4b6c8d031"
down_revision: str | None = "b4e7a20c9d31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _rows() -> list[Any]:
    """Read the direct-list rows under lock with their live provider keys."""
    providers = {
        row.harness: MODEL_PROVIDERS[row.provider_id].credential_provider.value
        for row in LISTING_ROWS.values()
        if row.per_credential
    }
    if not providers:
        return []
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT user_id, harness, versions FROM user_cli_models "
            "WHERE harness IN :harnesses ORDER BY user_id, harness FOR UPDATE"
        ).bindparams(sa.bindparam("harnesses", expanding=True)),
        {"harnesses": list(providers)},
    )
    result = []
    for user_id, harness, versions in rows:
        keys = {
            str(key)
            for key in bind.execute(
                sa.text(
                    "SELECT credential_id FROM user_credentials "
                    "WHERE user_id = :user_id AND provider = :provider "
                    "AND kind = 'api_key' AND revoked_at IS NULL"
                ),
                {"user_id": user_id, "provider": providers[harness]},
            ).scalars()
        }
        result.append((user_id, harness, versions, keys))
    return result


def _write(user_id: str, harness: str, versions: dict[str, Any]) -> None:
    """Write only versions, leaving queued requests and leases intact."""
    op.get_bind().execute(
        sa.text(
            "UPDATE user_cli_models SET versions = CAST(:versions AS jsonb) "
            "WHERE user_id = :user_id AND harness = :harness"
        ),
        {"versions": json.dumps(versions), "user_id": user_id, "harness": harness},
    )


def upgrade() -> None:
    """Move attributable direct lists to the key that listed them."""
    for user_id, harness, versions, live_keys in _rows():
        updated = {}
        for version, groups in versions.items():
            kept = {key: value for key, value in groups.items() if key != "api_key"}
            entry = groups.get("api_key")
            if entry and (lister := entry.get("listed_with")) in live_keys:
                current = kept.get(lister)
                if current is None or current["listed_at"] < entry["listed_at"]:
                    kept[lister] = entry
            if kept:
                updated[version] = kept
        _write(user_id, harness, updated)


def downgrade() -> None:
    """Restore each direct provider's newest good list to its shared group."""
    for user_id, harness, versions, live_keys in _rows():
        updated = {}
        for version, groups in versions.items():
            kept = {
                key: value
                for key, value in groups.items()
                if key not in live_keys and key != "api_key"
            }
            candidates = [
                value
                for key, value in groups.items()
                if (key in live_keys or key == "api_key") and value.get("models")
            ]
            if candidates:
                kept["api_key"] = max(candidates, key=lambda value: value["listed_at"])
            if kept:
                updated[version] = kept
        _write(user_id, harness, updated)
