"""Ask the platform which CLI, model and credential a review runs on, and lay them out.

Standard library only. `python -m review_core.ci.order --api-url URL --plugin NAME --home DIR
--env-file FILE --out FILE`, with the runner's SE key in SE_API_KEY.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from review_core.ci.guard import MIN_CREDENTIAL, _strings
from review_core.launcher.runners import RegistryError, load_registry, row_for

KEY_ENV = "SE_API_KEY"


class Refused(Exception):
    """The platform would not answer the order; `code` is its reason."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the platform's code beside its message."""
        super().__init__(message)
        self.code = code


def ask(
    api_url: str,
    plugin: str,
    key: str,
    said: dict[str, str | None],
    send: Callable | None = None,
) -> dict:
    """The plugin card's order, or Refused with the platform's code and message."""
    request = urllib.request.Request(
        f"{api_url.rstrip('/')}/settings/plugins/{plugin}/order",
        data=json.dumps(said).encode(),
        # The platform's edge answers 403 to urllib's own User-Agent (probed 2026-11-12).
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "code-review-order/1",
        },
        method="POST",
    )
    # A stalled connection ends in a minute, as the poster's GitHub calls do.
    opener = send or functools.partial(urllib.request.urlopen, timeout=60)
    try:
        with opener(request) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as exc:
        try:
            body = json.load(exc)
        except ValueError:
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        if isinstance(detail, dict):
            raise Refused(str(detail.get("code")), str(detail.get("message"))) from exc
        raise Refused(f"http_{exc.code}", str(detail or exc.reason)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", None) or "no answer within a minute"
        raise Refused("unreachable", f"{api_url} could not be reached: {reason}") from exc


def _secrets(text: str) -> list[str]:
    """The long strings of a login file: a JSON file's values, else its lines."""
    try:
        found = _strings(json.loads(text))
    except ValueError:
        found = text.splitlines()
    return [s for s in found if len(s) >= MIN_CREDENTIAL]


def lay_out(order: dict, home: Path, env_file: Path, key: str) -> list[str]:
    """Write the order's files under `home` and its variables to `env_file`, owner-only.

    Returns every secret value written, for the caller to mask. A file path that leaves `home`
    is refused: the paths come from a server, and the runner writes them.
    """
    home = home.resolve()
    secret = order["credential"] == "sign_in"
    masked: list[str] = []
    for name, text in order["files"].items():
        path = (home / name).resolve()
        if home not in path.parents:
            raise Refused("bad_path", f"the order names a file outside the run's home: {name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_text(text, encoding="utf-8")
        if secret:
            masked += _secrets(text)
    # Every value is one line: the platform builds them from tokens, model names and its own
    # gateway address (`plugin_runs.external_order`), so none is escaped here or in the workflow.
    variables = dict(order["env"])
    if secret or not order.get("key_env"):
        masked += [value for value in variables.values() if value]
    # Review (PR 1816), shown not to apply: the SE key is not masked here. It reaches the job as a
    # repository secret, whose value GitHub blanks in every step's log whatever variable holds it.
    if order.get("key_env"):
        variables[order["key_env"]] = key
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.touch(mode=0o600)
    env_file.write_text("".join(f"{k}={v}\n" for k, v in variables.items()), encoding="utf-8")
    return masked


def main(argv: list[str] | None = None) -> int:
    """Lay out the order and write its plain facts to --out; 0 also when the card is Off."""
    parser = argparse.ArgumentParser(prog="review_core.ci.order")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--plugin", required=True)
    parser.add_argument("--home", required=True, type=Path, help="the run's own HOME")
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path, help="where the order's facts go")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--pr", default=None)
    parser.add_argument("--registry", default=None, help="runners.toml instead of the packaged one")
    args = parser.parse_args(argv)
    key = os.environ.get(KEY_ENV, "")
    if not key:
        print(
            f"order: set {KEY_ENV} to the SE key of the admin who saved the card", file=sys.stderr
        )
        return 2
    try:
        order = ask(
            args.api_url, args.plugin, key, {"repository": args.repo, "pull_request": args.pr}
        )
        row = row_for(load_registry(args.registry), order["harness"], order["credential"])
        masked = lay_out(order, args.home, args.env_file, key)
    except RegistryError as exc:
        print(f"order: {exc}", file=sys.stderr)
        return 2
    except Refused as exc:
        if exc.code == "off":
            args.out.write_text(json.dumps({"status": "off"}) + "\n")
            print(f"order: {args.plugin} is switched off in Settings, Plugins; no review")
            return 0
        print(f"order: {args.plugin} was refused ({exc.code}): {exc}", file=sys.stderr)
        return 2
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for value in masked:
            print(f"::add-mask::{value}")
    facts = {k: order.get(k) for k in ("harness", "model", "effort", "credential")}
    facts |= {"status": "ok", "files": sorted(order["files"])}
    facts |= {"runner": row.name, "install": row.install}
    args.out.write_text(json.dumps(facts) + "\n")
    print(f"order: {facts['harness']} · {facts['model']} · effort {facts['effort']}"
          f" · {facts['credential']}")  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
