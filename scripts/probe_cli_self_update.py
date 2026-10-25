#!/usr/bin/env python3
"""Install a CLI release in a throwaway container, start it, and report whether
its binary changes; run without `--env`, then with the candidate switch."""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys

_WATCH = """\
set -u
{install}
bin="$(command -v {binary})" || {{ echo "probe: no {binary} on PATH"; exit 2; }}
digest() {{
  f="$(readlink -f "$bin")"; [ -f "$f" ] && sha256sum "$f" | cut -c1-16 || echo missing
}}
mark() {{ stat -L -c '%i %s %Y' "$bin" 2>/dev/null || echo missing; }}
before="$(digest)"
seen="$(mark)"
env {env} timeout {seconds} {run} </dev/null >/dev/null 2>&1 &
pid=$!
end=$((SECONDS + {seconds}))
while [ "$SECONDS" -lt "$end" ] && [ "$(mark)" = "$seen" ]; do sleep 0.5; done
sleep 2
after="$(digest)"
echo "probe: $bin before=$before after=$after"
[ "$before" = "$after" ] || exit 1
wait "$pid"; status=$?
# 124 is timeout stopping a run still going; any other failure never reached the CLI.
case "$status" in 0|124) exit 0 ;; esac
echo "probe: the run exited $status, so nothing was tested"; exit 3
"""


def container_script(
    *, install: str, binary: str, run: str, env: list[str], seconds: int
) -> str:
    """The bash the container runs: install, start `run` with `env`, watch the binary
    for `seconds`; exits 0 unchanged, 1 replaced, 3 when a failed run tested nothing."""
    for pair in env:
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*=.*", pair) is None:
            raise ValueError(f"--env takes NAME=VALUE, not {pair!r}")
    return _WATCH.format(
        install=install,
        binary=shlex.quote(binary),
        env=" ".join(shlex.quote(pair) for pair in env),
        seconds=seconds,
        run=run,
    )


def main(argv: list[str] | None = None) -> int:
    """Run the probe in Docker and print whether the CLI replaced itself."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="node:24.22.1-bookworm-slim")
    parser.add_argument(
        "--install", required=True, help="shell that installs the release"
    )
    parser.add_argument(
        "--bin", required=True, help="the command the install puts on PATH"
    )
    parser.add_argument("--run", required=True, help="the CLI's first real command")
    parser.add_argument(
        "--env", action="append", default=[], help="NAME=VALUE for the run"
    )
    parser.add_argument("--seconds", type=int, default=120)
    args = parser.parse_args(argv)
    script = container_script(
        install=args.install,
        binary=args.bin,
        run=args.run,
        env=args.env,
        seconds=args.seconds,
    )
    code = subprocess.run(
        ["docker", "run", "--rm", args.image, "bash", "-c", script], check=False
    ).returncode
    verdict = {
        0: "unchanged",
        1: "REPLACED ITSELF",
        3: "not tested, the run failed",
    }.get(code, f"probe failed ({code})")
    print(f"{args.bin} with env {args.env or 'none'}: {verdict}")
    return code


if __name__ == "__main__":
    sys.exit(main())
