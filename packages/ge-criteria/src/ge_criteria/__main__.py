"""CLI for the resilient platform verifier."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Never

from ge_cli_core.credential_channel import read_role_credential_channel
from ge_cli_core.models.job_env import refused_job_env_selector_names
from ge_core.models.credential import (
    PROVIDER_CREDENTIAL_ENV_NAMES,
    PROVIDER_ENV_SURFACE,
)
from ge_criteria.verifier import run


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        if "--judge-env" in message and "--judge-env-file" not in message:
            self.exit(
                2,
                "ge-rewardkit: error: --judge-env was removed; use an "
                "owner-private --judge-env-file\n",
            )
        if message.startswith("unrecognized arguments:"):
            self.exit(
                2,
                "ge-rewardkit: error: unrecognized arguments; use --help\n",
            )
        super().error(message)


def main() -> None:
    parser = _SafeArgumentParser(
        prog="ge-rewardkit",
        description="Run Rewardkit with dimension-level judge failure isolation.",
        allow_abbrev=False,
    )
    parser.add_argument("tests_dir")
    parser.add_argument("--workspace", default="/app")
    parser.add_argument("--output", default="/logs/verifier/reward.json")
    parser.add_argument(
        "--max-concurrent-programmatic", "--mcprog", "--mcp", type=int, default=8
    )
    parser.add_argument("--max-concurrent-llm", "--mcllm", "--mcl", type=int, default=8)
    parser.add_argument(
        "--max-concurrent-agent", "--mcagent", "--mca", type=int, default=2
    )
    parser.add_argument(
        "--judge-attempt-timeout",
        type=float,
        default=None,
        help="override rubric judge timeout; always capped by the verifier deadline",
    )
    parser.add_argument(
        "--judge-env-file",
        type=Path,
        help="mode-0600 RoleCredentialChannel JSON file; values never enter argv",
    )
    parser.add_argument("--judge", "-j", default=None)
    parser.add_argument("--model", "-m", default=None)
    parser.add_argument(
        "--redaction-file",
        default=None,
        help="mode-0600 JSON array of exact credential values to scrub",
    )
    args = parser.parse_args()

    if args.judge_env_file is not None:
        try:
            channel = read_role_credential_channel(args.judge_env_file)
        except ValueError as exc:
            parser.error(str(exc))
        refused = sorted(
            (set(channel.env) - PROVIDER_CREDENTIAL_ENV_NAMES)
            | (set(channel.unset) - PROVIDER_ENV_SURFACE)
        )
        if refused:
            parser.error(
                "judge credential channel contains unsupported names: "
                + ", ".join(refused)
            )
        for key in channel.unset:
            os.environ.pop(key, None)
        os.environ.update(channel.env)
    selectors = {
        name: value
        for name, value in (
            ("REWARDKIT_JUDGE", args.judge),
            ("REWARDKIT_MODEL", args.model),
        )
        if value is not None
    }
    refused_selectors = sorted(refused_job_env_selector_names(selectors))
    if refused_selectors:
        parser.error("unsupported judge selectors: " + ", ".join(refused_selectors))
    if args.judge:
        os.environ["REWARDKIT_JUDGE"] = args.judge
    if args.model:
        os.environ["REWARDKIT_MODEL"] = args.model

    result = run(
        args.tests_dir,
        workspace=args.workspace,
        output=args.output,
        max_concurrent_programmatic=args.max_concurrent_programmatic,
        max_concurrent_llm=args.max_concurrent_llm,
        max_concurrent_agent=args.max_concurrent_agent,
        judge_attempt_timeout=args.judge_attempt_timeout,
        redaction_file=args.redaction_file,
    )
    for name, score in result.items():
        print(f"{name}: {score}")


if __name__ == "__main__":
    main()
