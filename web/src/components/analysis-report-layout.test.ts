import { expect, it } from "vitest";

import { withoutComments } from "./analysis-report-layout";

it("leaves no comment behind when cutting one joins another together", () => {
  expect(withoutComments("before <!-<!-- inner -->- outer -->after")).toBe("before after");
});

it("keeps the prose around whole comments and an unclosed one", () => {
  expect(withoutComments("one <!-- a -->two <!-- b\nc -->\nthree <!-- open")).toBe("one two three <!-- open");
});
