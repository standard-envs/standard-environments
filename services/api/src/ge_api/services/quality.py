from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent

from ge_cli_core.harbor.pin import HARBOR_PINNED_VERSION as HARBOR_VERSION
from ge_cli_core.harbor.pin import pinned_harbor_version

QUALITY_AGENT = "claude-code"
QUALITY_MODEL = "claude-sonnet-4-6"


@dataclass(frozen=True, slots=True)
class QualityDefinition:
    harbor_version: str
    agent: str
    model: str
    criteria: tuple[str, ...]
    rubric_digest: str
    prompt_digest: str
    output_digest: str


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _harbor_contract():
    actual = pinned_harbor_version()
    if actual != HARBOR_VERSION:
        raise RuntimeError(
            f"quality checks require Harbor {HARBOR_VERSION}, found {actual}"
        )

    from harbor.analyze import checker
    from harbor.analyze.models import build_check_response_model, load_rubric
    from harbor.cli import quality_checker

    rubric = load_rubric(None)
    prompt_path = checker.PROMPTS_DIR / "check.txt"
    output_path = checker.PROMPTS_DIR / "check-output.txt"
    rubric_path = Path(quality_checker.__file__).parent / "default-rubric.toml"
    return (
        checker,
        build_check_response_model,
        rubric,
        rubric_path,
        prompt_path,
        output_path,
    )


def load_quality_definition() -> QualityDefinition:
    _, _, rubric, rubric_path, prompt_path, output_path = _harbor_contract()
    return QualityDefinition(
        harbor_version=HARBOR_VERSION,
        agent=QUALITY_AGENT,
        model=QUALITY_MODEL,
        criteria=tuple(sorted(criterion.name for criterion in rubric.criteria)),
        rubric_digest=_digest(rubric_path.read_bytes()),
        prompt_digest=_digest(prompt_path.read_bytes()),
        output_digest=_digest(output_path.read_bytes()),
    )


def _emitter(definition: QualityDefinition) -> str:
    criteria = json.dumps(list(definition.criteria), separators=(",", ":"))
    return dedent(
        f'''\
        """Normalize Harbor's validated quality result into verifier evidence."""

        import json
        import os
        import sys
        from pathlib import Path

        CRITERIA = tuple({criteria})
        VALID_OUTCOMES = {{"pass", "fail", "not_applicable"}}
        MAX_EXPLANATION_BYTES = 8192
        MAX_TOTAL_EXPLANATION_BYTES = 65536

        def bounded(value, remaining):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("explanation must be a non-empty string")
            data = value.encode("utf-8")[: min(MAX_EXPLANATION_BYTES, remaining)]
            return data.decode("utf-8", errors="ignore"), remaining - len(data)

        def atomic_json(path, document):
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(
                json.dumps(document, sort_keys=True, separators=(",", ":")) + "\\n"
            )
            os.replace(temporary, path)

        def main():
            result_path = Path(sys.argv[1])
            output_dir = Path(sys.argv[2])
            output_dir.mkdir(parents=True, exist_ok=True)
            reward_path = output_dir / "reward.json"
            details_path = output_dir / "reward-details.json"
            for stale in (reward_path, output_dir / "reward.txt", details_path):
                stale.unlink(missing_ok=True)

            try:
                document = json.loads(result_path.read_text())
                if not isinstance(document, dict) or set(document) != set(CRITERIA):
                    raise ValueError("quality result has the wrong criterion set")
                remaining = MAX_TOTAL_EXPLANATION_BYTES
                rows = []
                failed = False
                for name in CRITERIA:
                    check = document[name]
                    if not isinstance(check, dict):
                        raise ValueError(f"{{name}} must be an object")
                    outcome = check.get("outcome")
                    if outcome not in VALID_OUTCOMES:
                        raise ValueError(f"{{name}} has an invalid outcome")
                    reasoning, remaining = bounded(check.get("explanation"), remaining)
                    value = 0 if outcome == "fail" else 1
                    failed = failed or value == 0
                    rows.append(
                        {{
                            "id": name,
                            "name": name,
                            "value": value,
                            "raw": outcome,
                            "reasoning": reasoning,
                        }}
                    )
                atomic_json(
                    details_path,
                    {{
                        "quality": {{
                            "kind": "harbor_quality_check",
                            "judge": {{
                                "agent": "{definition.agent}",
                                "model": "{definition.model}",
                            }},
                            "attempts": 1,
                            "criteria": rows,
                        }}
                    }},
                )
                atomic_json(reward_path, {{"reward": 1, "quality": 0 if failed else 1}})
            except (
                OSError,
                UnicodeError,
                ValueError,
                TypeError,
                json.JSONDecodeError,
            ) as exc:
                reward_path.unlink(missing_ok=True)
                details_path.unlink(missing_ok=True)
                print(f"invalid quality result: {{exc}}", file=sys.stderr)
                return 1
            return 0


        if __name__ == "__main__":
            raise SystemExit(main())
        '''
    )


def _test_script() -> str:
    r"""The check wrapper's verifier, as bytes that will be `chmod +x`-ed.

    **Not `dedent`, and the reason is the shebang.** Harbor executes a `.sh`
    verifier *directly* (`harbor.utils.scripts.build_execution_command`: ".sh
    and unknown extensions: attempt direct execution"), so the kernel reads
    `#!` from byte 0. `dedent` finds the longest common leading whitespace, and
    the `printf '{"reward":0}\n'` line ends up containing a real newline once
    Python parses the literal -- which puts an unindented line in the middle of
    the block, so nothing is common, so nothing is stripped, so every line of
    the emitted script was indented by eight spaces and `#!/bin/bash` was not a
    shebang at all. It survived only because a shell that gets ENOEXEC falls
    back to interpreting the file itself.

    Written flat instead. `\n` is escaped so `printf` expands it in the
    container rather than Python expanding it here.
    """
    return (
        "#!/bin/bash\n"
        "set -u\n"
        "\n"
        "output=/logs/verifier\n"
        'mkdir -p "$output"\n'
        'rm -f "$output/reward.json" "$output/reward.txt" '
        '"$output/reward-details.json"\n'
        "if python3 /tests/validate.py check-result.json && "
        'python3 /tests/emit.py check-result.json "$output"; then\n'
        "  exit 0\n"
        "fi\n"
        'rm -f "$output/reward-details.json" "$output/reward.txt"\n'
        'printf \'{"reward":0}\\n\' > "$output/reward.json"\n'
        "exit 0\n"
    )


def assemble_quality_check_task(task_dir: Path, dest: Path) -> QualityDefinition:
    checker, build_response, rubric, _, prompt_path, _ = _harbor_contract()
    definition = load_quality_definition()
    checker.assemble_check_task(
        task_dir=Path(task_dir),
        rubric=rubric,
        template=prompt_path.read_text(),
        output_schema=build_response(rubric).model_json_schema(),
        dest=Path(dest),
    )
    tests = Path(dest) / "tests"
    (tests / "emit.py").write_text(_emitter(definition))
    script = tests / "test.sh"
    script.write_text(_test_script())
    script.chmod(0o755)
    return definition
