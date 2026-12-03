import { expect, it } from "vitest";

import { factsCompleteFor } from "./canonical-task-page";

it("treats a partial facts map as incomplete", /** A successful response that omits a task is not an answer. */ () => {
  const fact = { taskId: "a", runCount: 1, gradedTrialCount: 2 };
  expect(factsCompleteFor(["a"], new Map([["a", fact]]))).toBe(true);
  expect(factsCompleteFor(["a", "b"], new Map([["a", fact]]))).toBe(false);
  expect(factsCompleteFor(["a"], undefined)).toBe(false);
});
