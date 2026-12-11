"""Readers for Harbor's own output.

Nothing here computes a metric or reimplements Harbor behaviour -- these are
the small interpretations of Harbor's data that more than one of our surfaces
needs, kept in `ge_core` because the CLI cannot import the worker and the
worker cannot import the CLI (SPEC D11).
"""

from ge_cli_core.harbor.scoring import main_score

__all__ = ["main_score"]
