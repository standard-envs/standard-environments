import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Markdown } from "./markdown";
import { EDITOR_CODE_LANGUAGES, codeLanguage } from "@/lib/code-languages";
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

/** Keep the lightweight fence classifier aligned with the shared language registry. */
it("recognizes the same terminal languages and aliases as the editor registry", () => {
  for (const [id, item] of Object.entries(EDITOR_CODE_LANGUAGES)) {
    for (const language of [id, ...(item.aliases ?? [])]) {
      const node: Parameters<typeof isTerminalFence>[0] = { type: "element", tagName: "pre", properties: {}, children: [{ type: "element", tagName: "code", properties: { className: [`language-${language}`] }, children: [] }] };
      expect(isTerminalFence(node)).toBe(codeLanguage(language)?.chrome === "terminal");
    }
  }
});
