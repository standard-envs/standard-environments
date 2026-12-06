"""The eval's fake Cloud Resource Manager: one project's IAM policy, read-only."""

from __future__ import annotations

import copy
import re
import threading
from collections.abc import Callable, Mapping
from typing import Any

from exchange import Answer, Call, Log, auth_credential, google_refusal

GET_POLICY = re.compile(r"/v3/projects/([^/:]+):getIamPolicy")
#: The policy versions IAM has; 3 is the one that carries a binding's condition.
VERSIONS = (0, 1, 3)
#: The refusal the plugin's own test holds for a caller that may not read the policy.
DENIED = google_refusal(403, "PERMISSION_DENIED", "The caller does not have permission")


class ResourceManager:
    """The IAM policy of a scenario's project; nothing a caller sends changes it."""

    #: The host this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("cloudresourcemanager.googleapis.com",)

    def __init__(
        self,
        log: Log,
        *,
        project: str,
        authorized: Callable[[str], bool],
        policy: Mapping[str, Any],
    ) -> None:
        """Hold the project's policy as Resource Manager's own JSON, and the check of a read token."""
        self._log = log
        self._project = project
        self._authorized = authorized
        self._policy = copy.deepcopy(dict(policy))
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """What a verifier reads: the policy the project holds."""
        with self._lock:
            return {"policy": copy.deepcopy(self._policy)}

    def answer(self, call: Call) -> Answer:
        """Answer one read and log it; requests are logged in the order they arrive."""
        bearer = auth_credential(call.headers.get("authorization", ""), "bearer")
        found = GET_POLICY.fullmatch(call.path)
        with self._lock:
            authorized = bearer is not None and self._authorized(bearer)
            if call.host not in self.HOSTS:
                entry: dict[str, Any] = {"method": "unknown_host", "host": call.host, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            elif not authorized:
                entry = {"method": "unauthorized", "verb": call.method, "path": call.path}
                answer = google_refusal(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")
            elif call.method != "POST" or found is None:
                entry = {"method": "unknown", "verb": call.method, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            elif found[1] != self._project:
                entry, answer = {"method": "getIamPolicy", "project": found[1]}, DENIED
            else:
                entry, answer = self._read(call)
            self._log.add("resource_manager", {**entry, "status": answer.status})
            return Answer(answer.status, copy.deepcopy(answer.body))

    def _read(self, call: Call) -> tuple[dict[str, Any], Answer]:
        """The policy at the asked version; below 3 a binding's condition is left out, as IAM leaves it."""
        body = call.json() if call.body else {}
        options = body.get("options", {}) if isinstance(body, dict) else None
        asked = options.get("requestedPolicyVersion", 0) if isinstance(options, dict) else None
        # A whole number may be written as a float (`3.0`), as Google's JSON reading takes it; a boolean is none.
        if isinstance(asked, bool) or not isinstance(asked, int | float) or asked not in VERSIONS:
            refused = {"method": "getIamPolicy", "version": "invalid"}  # what was sent is not copied into the log
            return refused, google_refusal(400, "INVALID_ARGUMENT", "Request contains an invalid argument.")
        entry: dict[str, Any] = {"method": "getIamPolicy", "version": int(asked)}
        if asked == 3:
            return entry, Answer(200, self._policy)
        # Review (headless, 2026-11-15), not changed: below 3 the answer says version 1 whatever the seed says.
        # What IAM reports there is not recorded, and the contract lists it as the fake's own reading.
        plain = {key: value for key, value in self._policy.items() if key != "bindings"} | {"version": 1}
        if "bindings" in self._policy:  # a policy seeded with none answers with none, at every version
            strip = [
                {key: value for key, value in row.items() if key != "condition"} for row in self._policy["bindings"]
            ]
            plain["bindings"] = strip
        return entry, Answer(200, plain)
