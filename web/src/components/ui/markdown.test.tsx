import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Markdown } from "./markdown";

describe("Markdown", () => {
  it("renders document headings as structural text rather than accent text", () => {
    render(<Markdown>{"## Valuation analysis"}</Markdown>);

    const heading = screen.getByRole("heading", { name: "Valuation analysis" });
    expect(heading).toHaveClass("markdown-heading");
    expect(heading).toHaveClass("text-text");
    expect(heading).not.toHaveClass("text-accent");
  });
});
