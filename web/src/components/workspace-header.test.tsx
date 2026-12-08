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
    render(<WorkspaceHeader title="Runs" />);

    expect(screen.getByRole("banner")).toHaveClass("sticky", "top-0");
  });

  it("stays a normal grid row when its parent owns the layout", () => {
    render(<WorkspaceHeader title="Settings" sticky={false} />);

    expect(screen.getByRole("banner")).not.toHaveClass("sticky", "top-0");
  });

  it("keeps a 230px flex basis on the title column", async () => {
    render(
      <WorkspaceHeader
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

describe("WorkspaceHeader slim line (STA-291)", () => {
  it("is one slim line on every page: small padding and a base-size title", () => {
    render(<WorkspaceHeader title="Campaigns" />);

    expect(screen.getByRole("banner")).toHaveClass("py-1.5");
    expect(screen.getByRole("banner")).not.toHaveClass("py-3");
    expect(screen.getByRole("heading", { name: "Campaigns" })).toHaveClass("text-base");
  });

  it("keeps a wrapped row close to the next so a narrow screen stays slim", () => {
    render(<WorkspaceHeader title="Campaigns" actions={<button type="button">New</button>} />);

    const row = screen.getByRole("banner").firstElementChild!;
    expect(row).toHaveClass("gap-y-1.5");
    expect(row).not.toHaveClass("gap-y-3");
  });

  it("lets a long unbroken title shrink to its column so it wraps instead of being clipped", () => {
    render(<WorkspaceHeader title={"very-long-benchmark-name".repeat(6)} />);

    expect(screen.getByRole("heading")).toHaveClass("min-w-0", "break-words");
  });

  it("gives the description as the title's tooltip and shows no visible paragraph", () => {
    render(<WorkspaceHeader title="Harnesses" description="Explore the code. Make it your own." />);

    expect(screen.getByRole("heading", { name: "Harnesses" })).toHaveAttribute(
      "title",
      "Explore the code. Make it your own.",
    );
    const text = screen.getByText("Explore the code. Make it your own.");
    expect(text).toHaveClass("sr-only");
    expect(text.tagName).not.toBe("P");
  });

  it("describes the title to assistive tech from a visually hidden span, not only a tooltip", () => {
    render(<WorkspaceHeader title="Harnesses" description="Explore the code. Make it your own." />);

    const heading = screen.getByRole("heading", { name: "Harnesses" });
    expect(heading).toHaveAccessibleDescription("Explore the code. Make it your own.");
    const describedBy = heading.getAttribute("aria-describedby") ?? "";
    expect(document.getElementById(describedBy)).toHaveTextContent("Explore the code. Make it your own.");
  });

  it("adds no description wiring when the page has no description", () => {
    render(<WorkspaceHeader title="Runs" />);

    expect(screen.getByRole("heading", { name: "Runs" })).not.toHaveAttribute("aria-describedby");
  });

  it("needs a title, since a description is read through the heading it belongs to", () => {
    // @ts-expect-error a masthead with a description and no title is not a supported shape
    render(<WorkspaceHeader description="Explore the code." />);

    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  });

  it("keeps the meta chips and the actions on the line with the title", () => {
    render(
      <WorkspaceHeader
        title="Run activity"
        meta={<span>3 live</span>}
        actions={<button type="button">Refresh</button>}
      />,
    );

    const header = screen.getByRole("banner");
    expect(header).toContainElement(screen.getByText("3 live"));
    expect(header).toContainElement(screen.getByRole("button", { name: "Refresh" }));
  });

  it("replaces the icon with a back link and leaves the breadcrumb as plain text", () => {
    render(<WorkspaceHeader title="Apex Agents" back={{ href: "/benchmarks", breadcrumb: "benchmark / detail" }} />);

    const link = screen.getByRole("link", { name: "Back" });
    expect(link).toHaveAttribute("href", "/benchmarks");
    expect(link).toHaveClass("h-7", "w-7", "bg-accent-dim", "hover:bg-accent/20", "focus-visible:ring-2");
    expect(link.querySelector("svg")).toHaveClass("lucide-arrow-left");
    const breadcrumb = screen.getByText("benchmark / detail");
    expect(breadcrumb.closest("a, button")).toBeNull();
    expect(screen.queryByText("◈")).not.toBeInTheDocument();
    const before = link.compareDocumentPosition(screen.getByRole("heading", { name: "Apex Agents" }));
    expect(before & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("renders no link when no back link is given", () => {
    render(<WorkspaceHeader title="Settings" />);

    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.getByText("◈")).toBeInTheDocument();
  });
});
