import { expect, it } from "vitest";
import { canSelectTrial, toggleTrialSelection } from "./skill2env-trial-selection";

it("enforces the selection limit while allowing deselection and replacement", /** Check the existing server limit and replacement path. */ () => {
  const full = Array.from({length: 1000}, /** Give each selection a distinct ID. */ (_, index) => `trial-${index}`);
  expect(canSelectTrial(full, "trial-1000")).toBe(false);
  expect(canSelectTrial(full, "trial-0")).toBe(true);
  expect(toggleTrialSelection(full, "trial-1000", true)).toEqual(full);
  expect(toggleTrialSelection(full, "trial-0", true)).toEqual(full);
  const reduced = toggleTrialSelection(full, "trial-0", false);
  expect(reduced).toHaveLength(999);
  expect(reduced).not.toContain("trial-0");
  expect(canSelectTrial(reduced, "trial-1000")).toBe(true);
  const replaced = toggleTrialSelection(reduced, "trial-1000", true);
  expect(replaced).toHaveLength(1000);
  expect(replaced).toContain("trial-1000");
  expect(replaced).not.toContain("trial-0");
});
