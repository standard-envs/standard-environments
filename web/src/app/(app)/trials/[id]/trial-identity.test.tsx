import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import { TrialIdentity } from "./trial-review";

it("leads with the task name and copies the exact trial reference", async () => {
  const user = userEvent.setup();
  const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue();
  render(<TrialIdentity trialId="36af7554-ad7d-4141-b9bb-d31b12933aa0" taskName="pinchbench/earnings-analysis" />);
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("pinchbench/earnings-analysis");
  await user.click(screen.getByRole("button", { name: "Copy trial ID" }));
  expect(write).toHaveBeenCalledWith("36af7554-ad7d-4141-b9bb-d31b12933aa0");
  expect(screen.getByRole("status")).toHaveTextContent("Copied");
});

it("keeps an unavailable task and failed clipboard usable", async () => {
  const user = userEvent.setup();
  vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("denied"));
  render(<TrialIdentity trialId="retained-trial" />);
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Trial");
  await user.click(screen.getByRole("button", { name: "Copy trial ID" }));
  expect(screen.getByText("retained-trial")).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("Could not copy; select the ID above.");
});
