import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { expect, it, vi } from "vitest";

/** Isolate composer selection; actual geometry is verified separately in the browser. */
it("ignores refinement feedback when locating and counting composers", () => {
  const host = document.createElement("div");
  host.innerHTML = `<div data-aui-thread-root data-compact="true">
    <aside aria-label="Task QA controls"><textarea aria-label="Review feedback"></textarea></aside>
    <textarea aria-label="Message Task QA"></textarea><button>Send</button></div>`;
  const rects = [
    [0, 0, 390, 600], [0, 0, 390, 200], [0, 30, 120, 40],
    [20, 400, 350, 48], [300, 500, 60, 30],
  ];
  Array.from(host.querySelectorAll("*")).forEach((element, index) => {
    element.getBoundingClientRect = () => new DOMRect(...rects[index]);
  });
  const source = readFileSync("qa/task-qa-drawer.check.js", "utf8");
  const result = runInNewContext(source, {
    document: host, getComputedStyle: vi.fn(() => ({ position: "absolute" })), innerHeight: 844,
  });
  expect(result.checks.oneComposer).toBe(true);
  expect(result.textbox.width).toBe(350);
});
