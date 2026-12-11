"""Readers for Harbor's own output, re-exported from ge-cli-core, which both the CLI
and the worker import (SPEC D11); nothing here computes a metric."""

from ge_cli_core.harbor.scoring import main_score

__all__ = ["main_score"]
