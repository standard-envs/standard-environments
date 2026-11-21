"""Store direct lists by credential; an unattributable model list cannot be moved."""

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


def _last(entry: dict[str, Any]) -> str:
    """The newest listing or failed recheck recorded in an entry."""
    return entry.get("checked_at") or entry["listed_at"]


def _refusal(entry: dict[str, Any], key: str) -> dict[str, Any]:
    """A key's refusal without another key's listing metadata."""
    return {
        "models": [],
        "listed_at": _last(entry),
        "reason": "credential_unusable",
        "cause": None,
        "reported_version": None,
        "listed_with": None,
        "unusable": [key],
        "tried_catalog_fields": [],
    }


def upgrade() -> None:
    """Move attributable lists and each live key's refusal to its own entry."""
    for user_id, harness, versions, live_keys in _rows():
        updated = {}
        for version, groups in versions.items():
            kept = {key: value for key, value in groups.items() if key != "api_key"}
            entry = groups.get("api_key")
            if entry:
                lister = entry.get("listed_with")
                if lister in live_keys:
                    current = kept.get(lister)
                    if current is None or current["listed_at"] < entry["listed_at"]:
                        kept[lister] = {
                            **entry,
                            "unusable": (
                                [lister] if lister in entry.get("unusable", ()) else []
                            ),
                        }
                for key in set(entry.get("unusable", ())) & live_keys:
                    current = kept.get(key)
                    if current is None or _last(current) < _last(entry):
                        if current is not None and current.get("models"):
                            kept[key] = {
                                **current,
                                "unusable": [key],
                                "checked_at": _last(entry),
                                "checked_version": version,
                            }
                        else:
                            kept[key] = _refusal(entry, key)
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
            legacy = groups.get("api_key")
            refused = []
            for key in live_keys:
                current = groups.get(key)
                if legacy is not None and (
                    current is None or _last(legacy) > _last(current)
                ):
                    verdict = legacy
                else:
                    verdict = current
                if verdict is not None and key in verdict.get("unusable", ()):
                    refused.append(key)
            if candidates:
                kept["api_key"] = {
                    **max(candidates, key=lambda value: value["listed_at"]),
                    "unusable": sorted(refused),
                }
            elif refused:
                verdicts = [groups[key] for key in refused if key in groups]
                if legacy is not None:
                    verdicts.append(legacy)
                kept["api_key"] = {
                    **_refusal(max(verdicts, key=_last), refused[0]),
                    "unusable": sorted(refused),
                }
            if kept:
                updated[version] = kept
        _write(user_id, harness, updated)
