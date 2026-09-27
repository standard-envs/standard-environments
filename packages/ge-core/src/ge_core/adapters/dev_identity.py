"""Dev identity provider -- reads a header and believes it (D2).

This trusts its input completely and is unsafe anywhere reachable from a
network. That is the deal SPEC D2 makes: no auth in the prototype, but the
`IdentityProvider` seam exists so a real provider is a swap rather than a
refactor. The guard is `Settings.is_local` plus deployment discipline, not
anything in this file.

Two lookup paths, both provider-independent by construction:

  * the dev header (`X-Dev-User` by default) -> a fixture principal
  * `Authorization: Bearer ge-sk-...` -> an API key, which is how the CLI and
    CI authenticate and which survives the arrival of a real provider unchanged
    (SPEC 7).

Fixtures cover all three roles because most bugs in a capability-gated UI only
appear when you can actually be the other role.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from ge_core.config import IdentitySettings
from ge_core.ports.identity import Capability, Principal, Role

#: Built-in principals, one per role. `dev-reviewer` exists separately from
#: `dev-admin` because CAN_REVIEW on a contributor is a distinct case from
#: admin-implies-everything, and conflating them hides capability bugs.
DEFAULT_FIXTURES: tuple[Principal, ...] = (
    Principal(
        user_id="dev-contributor", role=Role.CONTRIBUTOR, display_name="Dev Contributor"
    ),
    Principal(
        user_id="dev-reviewer",
        role=Role.CONTRIBUTOR,
        capabilities=frozenset({Capability.CAN_REVIEW}),
        display_name="Dev Reviewer",
    ),
    Principal(user_id="dev-lab", role=Role.LAB, display_name="Dev Lab"),
    Principal(user_id="dev-dev", role=Role.DEV, display_name="Dev Friend"),
    Principal(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"),
)


class DevHeaderIdentity:
    """Fixture-backed `IdentityProvider` for local development.

    Conformance is structural, not by inheritance -- the adapters satisfy their
    ports by shape, which is what keeps the ports importable without dragging
    an implementation along.
    """

    def __init__(
        self,
        settings: IdentitySettings | None = None,
        *,
        principals: dict[str, Principal] | None = None,
        api_keys: dict[str, str] | None = None,
    ) -> None:
        self._settings = settings or IdentitySettings()
        self._principals = principals or {p.user_id: p for p in DEFAULT_FIXTURES}
        if self._settings.dev_fixtures_path is not None:
            self._principals.update(_load_fixtures(self._settings.dev_fixtures_path))
        #: key -> user_id. Local keys are `<prefix><user_id>`, which is guessable
        #: on purpose: there is nothing to protect here, and a developer should
        #: be able to write the header by hand.
        self._api_keys = api_keys or {
            f"{self._settings.api_key_prefix}{user_id}": user_id
            for user_id in self._principals
        }

    async def authenticate(self, headers: Mapping[str, str]) -> Principal | None:
        lowered = {key.lower(): value for key, value in headers.items()}

        bearer = lowered.get("authorization", "")
        if bearer.lower().startswith("bearer "):
            key = bearer[len("bearer ") :].strip()
            user_id = self._api_keys.get(key)
            if user_id is not None:
                return self._principals.get(user_id)
            return None  # a presented-but-wrong key is a failure, not a fallthrough

        header_value = lowered.get(self._settings.dev_header.lower())
        if header_value:
            return self._principals.get(header_value.strip())

        if self._settings.dev_default_user_id is not None:
            return self._principals.get(self._settings.dev_default_user_id)
        return None

    async def principal_for(self, user_id: str) -> Principal | None:
        return self._principals.get(user_id)


def _load_fixtures(path: Path) -> dict[str, Principal]:
    """Load a JSON list of Principal objects.

    Validated through the model rather than read as dicts, so a malformed
    fixture fails at startup with a field name instead of at request time with
    an AttributeError.
    """
    raw = json.loads(Path(path).read_text())
    principals = [Principal.model_validate(entry) for entry in raw]
    return {p.user_id: p for p in principals}
