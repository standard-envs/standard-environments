import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { expect, it, vi } from "vitest";

/** Exercise the browser check with retained short-pane dimensions and controlled scroll states. */
function checkPane(clientHeight: number, contentHeight: number, scrollTop: number, clipped = false) {
  const host = document.createElement("div");
  host.innerHTML = '<section><div>Transcript</div><footer><textarea aria-label="Message Task QA"></textarea><button>Send</button></footer></section>';
  const column = host.querySelector("section")!;
  Object.defineProperties(column, { clientHeight: { value: clientHeight }, scrollHeight: { value: contentHeight }, scrollTop: { value: scrollTop } });
  column.getBoundingClientRect = () => new DOMRect(322, 274.5, 578, clientHeight);
  host.querySelector("button")!.getBoundingClientRect = () => new DOMRect(813.6, clipped ? 495 : 338.5, 54.4, 30);
  return runInNewContext(readFileSync("qa/task-qa-short-pane.check.js", "utf8"), {
    document: host, getComputedStyle: vi.fn(() => ({ overflowY: "auto" })), innerHeight: 420,
  });
}

/** A short-pane check must exercise overflow rather than accepting an ordinary nonoverflowing column. */
it("rejects short-pane setup without actual overflow", () => {
  expect(() => checkPane(146, 146, 0)).toThrow("overflowingColumn");
});

/** Visible controls alone cannot prove the bottom of the overflowing column is reachable. */
it.each([0, 80])("rejects an overflowing pane before bottom scroll at %i", (scrollTop) => {
  expect(() => checkPane(146, 302, scrollTop)).toThrow("scrolledToBottom");
});

/** Reaching the bottom must also reveal the composer action inside the viewport. */
it("rejects clipped actions even after bottom scroll", () => {
  expect(() => checkPane(146, 302, 156.5, true)).toThrow("actionReachable");
});

/** Fractional browser layout can put scrollTop within one pixel of the integer height difference. */
it("accepts actual short-pane overflow after scrolling to the bottom", () => {
  const result = checkPane(146, 302, 156.5);
  expect(Object.values(result.checks).every(Boolean)).toBe(true);
  expect(result.scrollTop).toBe(156.5);
  expect(result.maxScroll).toBe(156);
});
