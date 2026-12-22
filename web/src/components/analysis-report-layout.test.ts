import { expect, it } from "vitest";

import { withoutComments } from "./analysis-report-layout";

it("leaves no comment behind when cutting one joins another together", () => {
  expect(withoutComments("before <!-<!-- inner -->- outer -->after")).toBe("before after");
});

// Rescanning the text for each comment takes far longer than the test timeout here.
it("cleans a long run of nested comments without rescanning the text", () => {
  const depth = 100_000;
  expect(withoutComments("a" + "<!-".repeat(depth) + "<!-- -->" + "- -->".repeat(depth) + "b")).toBe("ab");
});

it("keeps the prose around whole comments and an unclosed one", () => {
  expect(withoutComments("one <!-- a -->two <!-- b\nc -->\nthree <!-- open")).toBe("one two three <!-- open");
});
