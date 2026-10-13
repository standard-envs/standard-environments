import { expect, it } from "vitest";
import cases from "../../../packages/plugins/run-analysis/tests/fixtures/judge_metrics.json";
import { answerKeyCriteria, judgeMetrics } from "./judge-metrics";

it("picks the plain recall dimension, else exactly one namespace, and treats several namespaces as ambiguous", () => {
  /** A criterion row carrying only the dimension the selector reads. */
  const c = (dimension: string) => ({ dimension, criterion_id: `${dimension}-bug` });
  expect(answerKeyCriteria([c("recall"), c("validator/recall")])).toEqual([c("recall")]);
  expect(answerKeyCriteria([c("validator/recall"), c("architecture/findings")])).toEqual([c("validator/recall")]);
  expect(answerKeyCriteria([c("validator/recall"), c("security/recall")])).toEqual([]);
});

it.each(cases)("shares the extractor contract: $name", (example) => {
  const result = judgeMetrics(example.recall, example.submitted, example.criteria);
  for (const [key, value] of Object.entries(example.expected)) {
    if (value === null) expect(result[key]).toBeNull();
    else expect(result[key]).toBeCloseTo(value!, 12);
  }
});
