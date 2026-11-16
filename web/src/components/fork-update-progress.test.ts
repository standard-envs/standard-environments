import { expect, it, vi } from "vitest";

import { createForkUpdateProgress, type MemberState } from "./fork-update-progress";

it("notifies only the changed member and changed preview totals", () => {
  const progress = createForkUpdateProgress(3);
  const first = vi.fn();
  const second = vi.fn();
  const totals = vi.fn();
  const unsubscribe = progress.subscribe("first", first);
  progress.subscribe("second", second);
  progress.subscribeSummary(totals);
  const secondSnapshot = progress.get("second");
  const ready: MemberState = { kind: "ready", toVersion: 4, conflicts: ["instruction.md"] };
  progress.mark("first", ready);
  expect(first).toHaveBeenCalledTimes(1);
  expect(second).not.toHaveBeenCalled();
  expect(progress.get("second")).toBe(secondSnapshot);
  expect(progress.getSummary()).toEqual({ checking: 2, ready: 1 });
  const summary = progress.getSummary();
  const snapshot = progress.get("first");
  progress.mark("first", ready);
  expect(progress.get("first")).toBe(snapshot);
  expect(progress.getSummary()).toBe(summary);
  expect(first).toHaveBeenCalledTimes(1);
  expect(totals).toHaveBeenCalledTimes(1);
  progress.mark("first", { kind: "saving" });
  expect(progress.getSummary()).toEqual({ checking: 2, ready: 0 });
  const savingSummary = progress.getSummary();
  progress.mark("first", { kind: "saved", version: 5, state: "draft" });
  expect(progress.getSummary()).toBe(savingSummary);
  expect(progress.get("first").toVersion).toBe(4);
  expect(first).toHaveBeenCalledTimes(3);
  expect(totals).toHaveBeenCalledTimes(2);
  unsubscribe();
  progress.mark("first", { kind: "failed", message: "refused" });
  expect(first).toHaveBeenCalledTimes(3);
  expect(progress.get("first").toVersion).toBe(4);
});

it("tracks refusals and offscreen members through a complete preview and save", () => {
  const progress = createForkUpdateProgress(3);
  const totals = vi.fn();
  progress.subscribeSummary(totals);
  progress.mark("refused", { kind: "refused", message: "unsaved edits" });
  expect(progress.getSummary()).toEqual({ checking: 2, ready: 0 });
  progress.mark("saved", { kind: "ready", toVersion: 3, conflicts: [] });
  progress.mark("failed", { kind: "ready", toVersion: 4, conflicts: [] });
  expect(progress.getSummary()).toEqual({ checking: 0, ready: 2 });
  progress.mark("saved", { kind: "saving" });
  progress.mark("saved", { kind: "saved", version: 5, state: "accepted" });
  progress.mark("failed", { kind: "saving" });
  progress.mark("failed", { kind: "failed", message: "origin moved" });
  expect(progress.getSummary()).toEqual({ checking: 0, ready: 0 });
  expect(totals).toHaveBeenCalledTimes(5);
  expect(progress.get("saved")).toEqual({ toVersion: 3, state: { kind: "saved", version: 5, state: "accepted" } });
  expect(progress.get("failed")).toEqual({ toVersion: 4, state: { kind: "failed", message: "origin moved" } });
});
