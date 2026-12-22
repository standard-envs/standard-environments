import { describe, expect, it } from "vitest";

import { criterionForGrade, criterionKey } from "./criterion-key";

const review = { id: "g01", path: "steps/review/tests/recall/judge.toml", dimension: "review/recall" };
const validator = {
  id: "g01",
  path: "steps/validator/tests/recall/judge.toml",
  dimension: "validator/recall",
};

describe("criterionKey", () => {
  it("keeps a single-step criterion's bare id", () => {
    expect(criterionKey({ id: "g01", path: "tests/recall/judge.toml" })).toBe("g01");
  });

  it("tells apart two steps that reuse one id", () => {
    expect(criterionKey(review)).toBe("review/g01");
    expect(criterionKey(validator)).toBe("validator/g01");
  });
});

describe("criterionForGrade", () => {
  it("joins a grade to its own step's criterion when two steps share the id", () => {
    const criteria = [review, validator];
    expect(criterionForGrade(criteria, { criterionId: "g01", dimension: "validator/recall" })).toBe(
      validator,
    );
    expect(criterionForGrade(criteria, { criterionId: "g01", dimension: "review/recall" })).toBe(
      review,
    );
  });

  it("joins by id alone when the id is unique", () => {
    const only = { id: "c1", path: "tests/test_outputs.py", dimension: "" };
    expect(criterionForGrade([only], { criterionId: "c1", dimension: "reward" })).toBe(only);
    expect(criterionForGrade([only], { criterionId: "c2", dimension: "reward" })).toBeUndefined();
  });
});

it("labels native aggregation for every task inspector", async () => {
  const { aggregationLabel } = await import("./criterion-key");
  expect(aggregationLabel("reported")).toBe("verifier-defined scoring");
  expect(aggregationLabel("weighted_mean")).toBe("weighted_mean");
});

it("declines to assign a grade when its dimension cannot identify a shared id", () => {
  const sibling = { ...review, path: "steps/review/tests/recall/second.toml" };
  const criteria = [review, sibling, validator];
  expect(criterionForGrade(criteria, { criterionId: "g01", dimension: "review/recall" })).toBeUndefined();
  expect(criterionForGrade(criteria, { criterionId: "g01", dimension: "review/rubric" })).toBeUndefined();
  expect(criterionForGrade(criteria, { criterionId: "g01", dimension: "validator/recall" })).toBe(validator);
});
