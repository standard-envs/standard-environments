"""The trial's opening driver, run before any agent exists: the case's mail goes through the plugin's intake as one
Gmail notice, and its one event through `before`, as the worker and the runner take them in production."""

from __future__ import annotations

import argparse
import importlib
import json
import shutil
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

from replay import CASES, PLUGIN, Replay, found

from ge_core.plugin_exec import _checked_files, _place, job_token
from ge_core.plugin_step import load_step
from ge_core.plugin_trigger import StateEntry, TriggerContext, TriggerMessage, load_intake


def cursor(added_at: int) -> int:
    """The Gmail cursor just before the history record the case's mail was added at."""
    return added_at - 1


def _beside(function: object, name: str) -> ModuleType:
    """The module `name` of the package the loader imported `function`'s module in."""
    package = getattr(function, "__module__", "").split(".")[0]
    return importlib.import_module(f"{package}.{name}")


def case_mail(case: str) -> str:
    """The Gmail id of the mail the case records, which the world delivered."""
    alert = tomllib.loads((CASES / case / "case.toml").read_text(encoding="utf-8"))["alert"]
    return str(json.loads((PLUGIN / alert["email"]).read_text(encoding="utf-8"))["id"])


def main(argv: list[str] | None = None) -> int:
    """Seed the intake's state, run it on one notice, and when it makes exactly one event stage it, run `before`,
    lay triage's HOME and write the done marker; any other count exits 1 naming it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    replay = Replay.read(parser.parse_args(argv).settings)
    plugin, token = found(), job_token()
    intake, (before, _) = load_intake(plugin), load_step(plugin)
    if before is None:
        raise ValueError(f"{plugin.name} names no before step")
    sources, store, mailbox = (_beside(intake, name) for name in ("sources", "secret_store", "gmail.mailbox"))
    with store.SecretStore(replay.project, token=token) as secrets, mailbox.gmail_client(secrets) as gmail:
        address, added_at = gmail.address(), gmail.message(case_mail(replay.case)).history_id
    now = datetime.now(UTC)
    state = {
        # The cursor's key, as `_read` in `src/intake/ingest.py` names it.
        f"gmail-history:{address}": StateEntry(str(cursor(added_at)), now),
        sources.STATE_KEY: StateEntry(json.dumps(sources.stored_rows({})), now),
    }
    # A Gmail push notice, as `handle` in `ge_worker/plugin_triggers.py` hands it on.
    notice = TriggerMessage({}, json.dumps({"emailAddress": address, "historyId": str(added_at)}).encode())
    events = intake(TriggerContext(plugin.name, replay.project, state, token), [notice]).events
    if len(events) != 1:
        print(f"opening: the intake made {len(events)} events of {replay.case}'s mail, not one", file=sys.stderr)
        return 1
    event_file = _beside(before, "graph.alert_triage.layout").EVENT
    replay.inputs.mkdir(parents=True, exist_ok=True)
    # The bytes the API stages (`event_inputs` in `ge_api/plugin_inputs.py`).
    (replay.inputs / event_file).write_text(json.dumps(events[0].verdict, sort_keys=True))
    replay.work.mkdir(parents=True, exist_ok=True)
    files = _checked_files(before(replay.context(plugin, token)), plugin.role_names)
    # Triage's HOME as `_run_role` lays it: a copy of the inputs, an empty report folder, then `before`'s files.
    shutil.copytree(replay.inputs, replay.home / plugin.inputs.folder, symlinks=True)
    (replay.home / plugin.report.folder).mkdir()
    _place(replay.home, files.get(plugin.role_names[0], {}))
    replay.done.parent.mkdir(parents=True, exist_ok=True)
    replay.done.write_text(f"{events[0].key}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
