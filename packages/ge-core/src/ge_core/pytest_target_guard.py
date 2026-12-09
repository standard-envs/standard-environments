"""Keep an empty pytest target list from selecting the whole repository."""

import sys

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    """Stop before loading conftests when the caller named no test path."""
    options = early_config.known_args_namespace
    if not options.file_or_dir and not (options.help or options.version):
        print("no test files or directories were named", file=sys.stderr)
        raise SystemExit(5)
