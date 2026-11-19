import { render, screen } from "@testing-library/react";
import { compile } from "tailwindcss";
import { describe, expect, it } from "vitest";

import { WorkspaceHeader } from "./workspace-header";

/** Mount compiled Tailwind utilities for `element` and invoke `check` with its computed style. */
async function withCompiledStyle(
  element: Element,
  check: (style: CSSStyleDeclaration) => void,
): Promise<void> {
  const compiler = await compile("@tailwind utilities;");
  const sheet = document.createElement("style");
  sheet.textContent = compiler.build(Array.from(element.classList));
  document.head.appendChild(sheet);
  try {
    check(window.getComputedStyle(element));
  } finally {
    sheet.remove();
  }
}

describe("WorkspaceHeader positioning", () => {
  it("sticks on scrolling surfaces by default", () => {
    render(<WorkspaceHeader eyebrow="runs" />);

    expect(screen.getByRole("banner")).toHaveClass("sticky", "top-0");
  });

  it("stays a normal grid row when its parent owns the layout", () => {
    render(<WorkspaceHeader eyebrow="settings" sticky={false} />);

    expect(screen.getByRole("banner")).not.toHaveClass("sticky", "top-0");
  });

  it.each([false, true])(
    "keeps a 230px flex basis on the title column (compact=%s)",
    /** Verify cn() and Tailwind preserve the 230px wrap floor in normal and compact modes. */
    async (compact) => {
    render(
      <WorkspaceHeader
        compact={compact}
        eyebrow="authoring center"
        title="Evaluations"
        description="This is where all your forked and custom evaluations go."
        actions={<button type="button">+ New task</button>}
      />,
    );
    const titleColumn = screen.getByRole("heading", { name: "Evaluations" }).parentElement!;
    await withCompiledStyle(titleColumn, /** Verify grow, shrink and 230px wrap floor. */ (style) => {
      expect(style.flexGrow).toBe("1");
      expect(style.flexShrink).toBe("1");
      expect(style.flexBasis).toBe("230px");
    });
  });
});
