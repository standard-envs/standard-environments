"""Give the local mise launchers an explicit label before starting a service."""

from __future__ import annotations

import os
import sys

from dotenv import dotenv_values


def main() -> None:
    """Use the local label only when the process and dotenv leave it unset."""
    command = sys.argv[1:]
    if not command:
        raise SystemExit("usage: dev_launch.py COMMAND [ARG ...]")
    name = "ge_environment_name"
    if not any(key.casefold() == name for key in os.environ) and not any(
        key.casefold() == name and value is not None
        for key, value in dotenv_values(".env", interpolate=False).items()
    ):
        os.environ["GE_ENVIRONMENT_NAME"] = "local"
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()
