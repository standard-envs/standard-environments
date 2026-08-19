"""CLI for the resilient platform verifier."""

from __future__ import annotations

import argparse
import os

from ge_criteria.verifier import run


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ge-rewardkit",
        description="Run Rewardkit with dimension-level judge failure isolation.",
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
        "--judge-env", "--je", action="append", default=[], metavar="KEY=VALUE"
    )
    parser.add_argument("--judge", "-j", default=None)
    parser.add_argument("--model", "-m", default=None)
    parser.add_argument(
        "--redaction-file",
        default=None,
        help="mode-0600 JSON array of exact credential values to scrub",
    )
    args = parser.parse_args()

    for entry in args.judge_env:
        key, separator, value = entry.partition("=")
        if not separator or not key:
            parser.error(f"--judge-env expects KEY=VALUE, got: {entry!r}")
        os.environ[key] = value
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
