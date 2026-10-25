from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from ge_core.adapters.subscription_taxonomy import (
    SubscriptionTaxonomyClassifier,
    run_process,
)
from ge_core.task_taxonomy import (
    TAXONOMY_REGISTRY,
    ClassificationError,
    TaxonomyAxis,
    TaxonomyEvidence,
    parse_subscription_routes,
)

AGY, CODEX = "agy/gemini-3.8-flash:low", "codex/gpt-6-sol:low"


def _evidence() -> TaxonomyEvidence:
    return TaxonomyEvidence(
        task_id="task-1",
        benchmark_id="chemistry",
        title="Plan an organic synthesis",
        summary="Find an efficient synthesis route.",
        instructions="Use the available reagents and explain the route.",
        readme="",
        source_labels=(),
        declared_tools=(),
        runtime_shape=(),
    )


def _output() -> dict[str, object]:
    primaries = {
        TaxonomyAxis.DOMAIN: "natural_sciences",
        TaxonomyAxis.CAPABILITY: "planning_optimization",
    }
    output: dict[str, object] = {}
    for axis in TaxonomyAxis:
        value: dict[str, object] = {
            "scores": {
                term.key: 0.95 if term.key in {"engineering", "text_only"} else 0.05
                for term in TAXONOMY_REGISTRY.terms_for(axis)
            }
        }
        if axis in primaries:
            value.update(primary_key=primaries[axis], primary_confidence=0.98)
        output[axis.value] = value
    return output


def _agy_envelope(**overrides: object) -> bytes:
    envelope: dict[str, object] = {
        "status": "SUCCESS",
        "response": "```json\n{}\n```",
        "structured_output": _output(),
    }
    envelope.update(overrides)
    return json.dumps(envelope).encode()


class FakeClis:
    """Stands in for both CLIs and records every argv it was asked to run."""

    def __init__(self, *, agy: bytes | Exception, codex: str | Exception) -> None:
        self.agy = agy
        self.codex = codex
        self.argv: list[list[str]] = []
        self.stdin: list[bytes | None] = []
        self.active = 0
        self.peak = 0

    async def __call__(
        self, argv: list[str], cwd: Path, timeout: float, stdin: bytes | None
    ) -> tuple[int, bytes]:
        self.argv.append(argv)
        self.stdin.append(stdin)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.01)
            if argv[0] == "agy":
                if isinstance(self.agy, Exception):
                    raise self.agy
                return 0, self.agy
            if isinstance(self.codex, Exception):
                raise self.codex
            answer = Path(argv[argv.index("--output-last-message") + 1])
            answer.write_text(self.codex)
            return 0, b""
        finally:
            self.active -= 1


def _classifier(clis: FakeClis, **kwargs: object) -> SubscriptionTaxonomyClassifier:
    return SubscriptionTaxonomyClassifier(routes=(AGY, CODEX), runner=clis, **kwargs)  # type: ignore[arg-type]


async def test_agy_structured_output_is_parsed_and_the_route_recorded() -> None:
    clis = FakeClis(agy=_agy_envelope(), codex=RuntimeError("unused"))

    result = await _classifier(clis).classify(_evidence())

    assert result.error is None
    assert result.resolved_model == AGY
    primaries = {
        item.axis: item.primary.key for item in result.decisions if item.primary
    }
    assert primaries[TaxonomyAxis.DOMAIN] == "natural_sciences"
    assert [call[0] for call in clis.argv] == ["agy"]
    argv = clis.argv[0]
    assert argv[argv.index("--model") + 1] == "gemini-3.8-flash"
    assert argv[argv.index("--effort") + 1] == "low"
    assert "--json-schema" in argv
    assert "Plan an organic synthesis" in argv[-1]
    assert clis.stdin == [None]
    assert result.usage is not None
    assert (result.usage.cost_usd, result.usage.model) == (0, AGY)


async def test_agy_failure_falls_over_to_codex() -> None:
    clis = FakeClis(agy=OSError("agy exhausted"), codex=json.dumps(_output()))

    result = await _classifier(clis).classify(_evidence())

    assert result.error is None
    assert result.resolved_model == CODEX
    assert [call[0] for call in clis.argv] == ["agy", "codex"]
    codex = clis.argv[1]
    assert codex[codex.index("--model") + 1] == "gpt-6-sol"
    assert codex[-1] == "-"
    assert clis.stdin[1] is not None
    assert b"Plan an organic synthesis" in clis.stdin[1]
    schema = Path(codex[codex.index("--output-schema") + 1])
    assert not schema.exists()  # the scratch directory is removed after the call


async def test_subscription_prompt_carries_every_axis_interpretation() -> None:
    """Subscription fallback distinguishes the subject from tools and formatting."""
    clis = FakeClis(agy=OSError("use Codex"), codex=json.dumps(_output()))
    await _classifier(clis).classify(_evidence())
    prompt = clis.stdin[1]
    assert prompt is not None
    for axis in TaxonomyAxis:
        definition = TAXONOMY_REGISTRY.policy_for(axis).definition
        assert definition
        assert definition.encode() in prompt


@pytest.mark.parametrize(
    "agy",
    [
        _agy_envelope(status="RESOURCE_EXHAUSTED"),
        _agy_envelope(structured_output=None),
        b'{"status":"SUCCESS","response":"```json\\n{}\\n```"}',
        b"not json",
        b"[]",
        _agy_envelope(structured_output={**_output(), "extra": {}}),
        TimeoutError(),
    ],
    ids=[
        "exhausted",
        "null-output",
        "fenced-prose-only",
        "not-json",
        "not-an-object",
        "extra-axis",
        "timeout",
    ],
)
async def test_an_agy_answer_that_is_not_strict_json_falls_over(
    agy: bytes | Exception,
) -> None:
    clis = FakeClis(agy=agy, codex=json.dumps(_output()))

    result = await _classifier(clis).classify(_evidence())

    assert result.resolved_model == CODEX


async def test_codex_output_that_breaks_the_schema_is_rejected() -> None:
    broken = _output()
    domain = broken["domain"]
    assert isinstance(domain, dict)
    domain["primary_key"] = "not_a_domain"
    clis = FakeClis(agy=b"not json", codex=json.dumps(broken))

    result = await _classifier(clis).classify(_evidence())

    assert result.error is ClassificationError.SCHEMA
    assert result.decisions == ()


async def test_both_routes_failing_at_the_process_level_is_a_transport_failure() -> (
    None
):
    clis = FakeClis(agy=OSError("gone"), codex=TimeoutError())

    result = await _classifier(clis).classify(_evidence())

    assert result.error is ClassificationError.TRANSPORT
    assert result.resolved_model is None
    assert result.usage is not None
    assert (result.usage.cost_usd, result.usage.model) == (0, None)
    assert [call[0] for call in clis.argv] == ["agy", "codex"]


async def test_concurrency_is_bounded_across_calls() -> None:
    clis = FakeClis(agy=_agy_envelope(), codex="")
    classifier = _classifier(clis, max_concurrency=2)

    await asyncio.gather(*(classifier.classify(_evidence()) for _ in range(6)))

    assert clis.peak == 2
    assert len(clis.argv) == 6


async def test_run_process_kills_a_call_that_outlives_its_timeout() -> None:
    with pytest.raises(TimeoutError):
        await run_process(
            [sys.executable, "-c", "import time; time.sleep(30)"], Path.cwd(), 0.3
        )


async def test_run_process_returns_the_exit_code_and_stdout() -> None:
    code, out = await run_process(
        [sys.executable, "-c", "print('ok'); raise SystemExit(3)"], Path.cwd(), 10
    )

    assert (code, out.strip()) == (3, b"ok")


async def test_run_process_feeds_stdin_and_rejects_an_oversized_argument() -> None:
    code, out = await run_process(
        [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"],
        Path.cwd(),
        10,
        b"x" * 300_000,
    )
    assert (code, out.strip()) == (0, b"300000")
    # Past the whole argv limit: Linux caps one argument at 128 KiB, macOS does not.
    oversized = "x" * (os.sysconf("SC_ARG_MAX") + 1)
    with pytest.raises(OSError):
        await run_process([sys.executable, "-c", "pass", oversized], Path.cwd(), 10)


async def test_routes_are_configurable_with_a_reasoning_effort_each() -> None:
    codex = "codex/gpt-6-luna:medium"
    clis = FakeClis(agy=OSError("unused"), codex=json.dumps(_output()))

    result = await SubscriptionTaxonomyClassifier(
        routes=parse_subscription_routes(f"{codex},agy/gemini-3.8-flash"),
        runner=clis,
    ).classify(_evidence())

    assert result.resolved_model == codex
    argv = clis.argv[0]
    assert argv[argv.index("--model") + 1] == "gpt-6-luna"
    assert 'model_reasoning_effort="medium"' in argv
    assert [call[0] for call in clis.argv] == ["codex"]


@pytest.mark.parametrize(
    "spec", ["", "agy", "gemini/x", "agy/x:max", "agy/x,", "agy/x:low;codex/y"]
)
def test_invalid_route_specs_are_refused(spec: str) -> None:
    with pytest.raises(ValueError):
        parse_subscription_routes(spec)


async def test_an_off_schema_answer_names_the_route_that_gave_it() -> None:
    broken = _output()
    del broken["domain"]
    clis = FakeClis(agy=_agy_envelope(structured_output=broken), codex=OSError("x"))

    result = await _classifier(clis).classify(_evidence())

    assert result.error is ClassificationError.SCHEMA
    assert result.usage is not None and result.usage.model == AGY


async def test_the_clis_never_inherit_the_workers_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GE_API_TAXONOMY_OPENROUTER_API_KEY", "sk-secret")
    code, out = await run_process(
        [sys.executable, "-c", "import os; print(sorted(os.environ))"],
        Path.cwd(),
        10,
    )

    assert code == 0
    assert b"GE_API_TAXONOMY_OPENROUTER_API_KEY" not in out
    assert b"PATH" in out


async def test_run_process_gives_a_pinned_cli_its_row_settings(tmp_path) -> None:
    """Review finding: agy must run with auto-update off, or it replaces its pin."""
    agy = tmp_path / "agy"
    agy.write_text('#!/bin/sh\necho "auto-update-off=$AGY_CLI_DISABLE_AUTO_UPDATE"\n')
    agy.chmod(0o755)

    code, out = await run_process([str(agy)], tmp_path, 10)

    assert (code, out.strip()) == (0, b"auto-update-off=true")
