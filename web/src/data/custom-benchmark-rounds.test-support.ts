const DIGEST = `sha256:${"b".repeat(64)}`;

/** One round as `GET /custom-benchmarks/{id}/rounds` returns it (`CustomBenchmarkRoundRead`). */
export function roundWire(overrides: Record<string, unknown> = {}) {
  return {
    group_id: "11111111-0000-4000-8000-0000000000aa",
    group_submitted_at: "2026-10-01T12:00:00Z",
    configuration: {
      digest: DIGEST,
      model_provider: "openai",
      model_name: "gpt-test",
      model_quantization: null,
      harness: "codex",
      harness_version: "1.0.0",
      reasoning_effort: "high",
      agent_options: { reasoning_effort: "high" },
      judges: [
        {
          backend: "task_default",
          model: "task_default",
          effort: "provider_default",
          model_quantization: null,
          trial_count: 3,
        },
      ],
    },
    round_number: 1,
    score: 0.5,
    best_grade: 1,
    task_count: 3,
    covered_tasks: 3,
    complete: true,
    completed_at: "2026-10-01T12:00:00Z",
    full_marks_tasks: 1,
    cost_usd: 0.3,
    cost_covered_tasks: 2,
    cost_per_full_marks_task: 0.3,
    reward_per_dollar: 5,
    input_tokens: 3000,
    cache_tokens: 900,
    output_tokens: 300,
    token_covered_tasks: 2,
    cache_ratio: 0.3,
    runtime_seconds: 180,
    runtime_covered_tasks: 3,
    attempt_count: 3,
    retry_rate: 0,
    timeout_trials: 0,
    timeout_rate: 0,
    error_trials: 1,
    error_rate: 0.25,
    ...overrides,
  };
}

/** A rounds page as the API returns it. */
export function roundsPageWire(
  items: readonly Record<string, unknown>[],
  unattributed: readonly { group_id: string; failed_trials: number }[] = [],
) {
  return {
    items,
    total: items.length,
    limit: 500,
    offset: 0,
    benchmark_id: "5d0c1e2f-0000-4000-8000-00000000c0de",
    unattributed_failures: unattributed,
  };
}
