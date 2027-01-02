import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { WorkflowTabs } from "./team-comparison-chrome";

afterEach(cleanup);

it("draws every workflow panel bold and still selects as the arrows move", () => {
  const choose = vi.fn();
  render(<WorkflowTabs active="comparison" choose={choose} team panel="board" />);
  const [comparison, role] = screen.getAllByRole("tab");
  expect(comparison).toHaveClass("font-bold", "border-accent", "text-accent");
  expect(role).toHaveClass("font-bold", "border-transparent", "text-muted");
  fireEvent.keyDown(comparison!, { key: "ArrowRight" });
  expect(choose).toHaveBeenCalledWith("role");
  expect(role).toHaveFocus();
});
