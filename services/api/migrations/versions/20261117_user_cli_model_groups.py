"""Key stored CLI model lists by credential kind, one list per user, CLI and kind, in
place of one per sign-in (2026-11-17). Revision ID: 5d3a9e1c7b42."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "5d3a9e1c7b42"
down_revision: str | None = "3a2668370544"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The `versions` keys a group is stored under: the credential kinds' values.
KINDS = frozenset({"oauth_subscription", "api_key", "admin_key"})
#: The fields every entry carries, in either shape.
FIELDS = ("models", "listed_at", "reason", "cause", "reported_version")


def _rows() -> list[Any]:
    """Every row's key and `versions`, locked for the rewrite."""
    return list(
        op.get_bind().execute(
            sa.text(
                "SELECT user_id, harness, versions FROM user_cli_models "
                "ORDER BY user_id, harness FOR UPDATE"
            )
        )
    )


def _write(user_id: str, harness: str, versions: dict[str, Any]) -> None:
    """Store `versions`, leaving the row's requests as they are."""
    op.get_bind().execute(
        sa.text(
            "UPDATE user_cli_models SET versions = CAST(:versions AS jsonb) "
            "WHERE user_id = :user_id AND harness = :harness"
        ),
        {"versions": json.dumps(versions), "user_id": user_id, "harness": harness},
    )


def _attempted(entry: dict[str, Any]) -> str:
    """When an entry was last listed or, for a kept list, last tried."""
    return str(entry.get("checked_at") or entry["listed_at"])


def _fields(entry: dict[str, Any]) -> dict[str, Any]:
    """An entry's shared fields, with a kept list's `checked_at` when it has one."""
    kept = {"checked_at": entry["checked_at"]} if entry.get("checked_at") else {}
    return {**{field: entry.get(field) for field in FIELDS}, **kept}


def _grouped(versions: dict[str, Any], sign_ins: dict[str, str]) -> dict[str, Any]:
    """Each release's newest good entry per kind, a failure only for a kind with none;
    a live sign-in whose own newest entry was refused is in its kind's `unusable`."""
    newest: dict[str, dict[str, Any]] = {}
    for entries in versions.values():
        for sign_in, entry in entries.items():
            if sign_in in sign_ins and (
                sign_in not in newest or _attempted(entry) > _attempted(newest[sign_in])
            ):
                newest[sign_in] = entry
    # Review (2026-11-18), shown invalid: the `listed_with` sign-in whose own newest
    # entry was refused stays in `unusable`. The sweep writes the same state when that
    # sign-in is refused later (`record_listing` keeps the list), and on main it read
    # `credential_unusable` at its newest release too.
    unusable: dict[str, list[str]] = {}
    for sign_in, entry in sorted(newest.items()):
        if entry["reason"] == "credential_unusable":
            unusable.setdefault(sign_ins[sign_in], []).append(sign_in)
    grouped: dict[str, Any] = {}
    for version, entries in versions.items():
        by_kind: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for sign_in, entry in entries.items():
            if sign_in in sign_ins:
                by_kind.setdefault(sign_ins[sign_in], []).append((sign_in, entry))
        for kind, held in by_kind.items():
            good = [(sign_in, entry) for sign_in, entry in held if entry["models"]]
            # As the sweep stores it, the group fails with a refusal only when each
            # sign-in was refused, since a refused one reads its own from `unusable`.
            shown = [
                item for item in held if item[1]["reason"] != "credential_unusable"
            ]
            lister, chosen = max(
                good or shown or held, key=lambda item: item[1]["listed_at"]
            )
            grouped.setdefault(version, {})[kind] = {
                **_fields(chosen),
                "listed_with": lister if chosen["models"] else None,
                "unusable": unusable.get(kind, []),
            }
    # The sweep records a failure only for a group with no good list (it keeps that
    # list), so a newer failure never hides an older good list from a read.
    listed = {
        kind for held in grouped.values() for kind, e in held.items() if e["models"]
    }
    # As within one release, a kind with a failure that is not a refusal keeps no
    # refusal, since a read that falls back to the newest entry would show it to all.
    failed = {
        kind
        for held in grouped.values()
        for kind, e in held.items()
        if e["reason"] not in (None, "credential_unusable")
    }
    return {
        version: kept
        for version, held in grouped.items()
        if (
            kept := {
                k: e
                for k, e in held.items()
                if e["models"]
                or (
                    k not in listed
                    and (k not in failed or e["reason"] != "credential_unusable")
                )
            }
        )
    }


def upgrade() -> None:
    """Regroup each row's lists by the kind of the live sign-in that holds each list.
    Queued per-sign-in requests stay; the claim moves each to its sign-in's group."""
    bind = op.get_bind()
    for user_id, harness, versions in _rows():
        sign_ins = {
            str(credential_id): kind
            for credential_id, kind in bind.execute(
                sa.text(
                    "SELECT credential_id, kind FROM user_credentials "
                    "WHERE user_id = :user_id AND revoked_at IS NULL"
                ),
                {"user_id": user_id},
            )
        }
        # Review (2026-11-18), shown invalid: until Deploy the outgoing API finds no
        # list under a sign-in here, so its own worker lists that sign-in again under
        # its id, which `group_entries` skips; a launch meanwhile is told to retry,
        # and nothing is lost.
        _write(user_id, harness, _grouped(versions, sign_ins))


def downgrade() -> None:
    """Put each group's good list back under the sign-in that listed it; a failure
    with no lister is dropped, and the old read asks for a listing of it again."""
    for user_id, harness, versions in _rows():
        legacy: dict[str, Any] = {}
        for version, groups in versions.items():
            for key, entry in groups.items():
                if key not in KINDS:
                    sign_in, kept = key, entry
                elif entry.get("listed_with"):
                    sign_in, kept = entry["listed_with"], _fields(entry)
                else:
                    continue
                at = legacy.setdefault(version, {})
                # An outgoing worker that listed a sign-in during the deploy left both
                # shapes for it; the later list is the one put back.
                if sign_in not in at or at[sign_in]["listed_at"] < kept["listed_at"]:
                    at[sign_in] = kept
        _write(user_id, harness, legacy)
    # Main reads only per-sign-in requests, so every pending request is dropped.
    op.get_bind().execute(sa.text("UPDATE user_cli_models SET requested = '[]'::jsonb"))
