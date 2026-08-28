import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { WorkspaceHeader } from "./workspace-header";

describe("WorkspaceHeader positioning", () => {
  it("sticks on scrolling surfaces by default", () => {
    render(<WorkspaceHeader eyebrow="runs" />);

    expect(screen.getByRole("banner")).toHaveClass("sticky", "top-0");
  });

  it("stays a normal grid row when its parent owns the layout", () => {
    render(<WorkspaceHeader eyebrow="settings" sticky={false} />);

    expect(screen.getByRole("banner")).not.toHaveClass("sticky", "top-0");
  });
});
