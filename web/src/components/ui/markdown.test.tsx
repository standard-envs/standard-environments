import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Markdown } from "./markdown";

describe("Markdown code fences", () => {
  it("uses terminal styling for shell aliases and leaves other fences alone", () => {
    render(<Markdown>{"```sh\necho hello\n```\n\n```python\nprint('hello')\n```\n\n```\nplain\n```"}</Markdown>);
    const shell = screen.getByText("echo hello").closest("pre");
    expect(shell).toHaveAttribute("data-theme", "dark");
    expect(shell).toHaveClass("bg-bg", "text-text", "border-border", "rounded-lg");
    expect(screen.getByText("print('hello')").closest("pre")).not.toHaveAttribute("data-theme");
    expect(screen.getByText("plain").closest("pre")).not.toHaveAttribute("data-theme");
  });
});
