import { expect, it } from "vitest";
import cases from "../../../packages/plugins/run-analysis/tests/fixtures/judge_metrics.json";
import { judgeMetrics } from "./judge-metrics";

it.each(cases)("shares the extractor contract: $name", (example) => {
  const result = judgeMetrics(example.recall, example.submitted, example.criteria);
  for (const [key, value] of Object.entries(example.expected)) {
    if (value === null) expect(result[key]).toBeNull();
    else expect(result[key]).toBeCloseTo(value!, 12);
  }
});
