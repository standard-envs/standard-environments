import { expect, it } from "vitest";

import { remainingNote } from "./delete-notes";

const nothingLeft = { later: 0, still_running: 0, held_back: 0 };

it("names the held-back reasons when the preview counted those runs", () => {
  expect(remainingNote({ ...nothingLeft, held_back: 2 }, 2, 0, "the draft stays until then")).toBe(
    "2 runs still to remove; the draft stays until then. Some are held back by another user's run, a share, an analysis or a public score.",
  );
});

// Review (PR 895): a run started after the preview leaves runs the preview never counted.
it("asks for a fresh preview when more runs remain than the preview left", () => {
  expect(remainingNote(nothingLeft, 1, 0, "the draft stays until then")).toBe(
    "1 run still to remove; the draft stays until then. A run started after the preview; Delete again once it finishes.",
  );
  expect(remainingNote({ ...nothingLeft, later: 1 }, 3, 0, "the benchmark is archived until then")).toBe(
    "3 runs still to remove; the benchmark is archived until then. Runs started after the preview; Delete again once they finish.",
  );
});

it("counts with the caller's noun, as a draft counts gates and checks beside runs", () => {
  const noun = ["run or check", "runs or checks"] as const;
  expect(remainingNote(nothingLeft, 2, 0, "the draft stays until then", noun)).toBe(
    "2 runs or checks still to remove; the draft stays until then. Runs or checks started after the preview; Delete again once they finish.",
  );
});
