import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Markdown } from "./markdown";
import { isTerminalFence } from "./terminal-block";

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

it.each(["bash", "sh", "shell", "zsh", "console"])("recognizes %s as a terminal fence", (language) => {
  const node: Parameters<typeof isTerminalFence>[0] = { type: "element", tagName: "pre", properties: {}, children: [{ type: "element", tagName: "code", properties: { className: [`language-${language}`] }, children: [] }] };
  expect(isTerminalFence(node)).toBe(true);
});
