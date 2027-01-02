import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { TerminalBlock } from "./terminal-block";

describe("TerminalBlock", () => {
  it("preserves selectable command text and keeps its decorative prompt out of accessibility and selection", () => {
    render(<TerminalBlock label="Install command" prompt action={<button>Copy command</button>}>{"se auth\nse run"}</TerminalBlock>);
    const pre = screen.getByLabelText("Install command");
    expect(pre.tagName).toBe("PRE");
    expect(pre).toHaveAttribute("role", "region");
    expect(pre).toHaveAttribute("tabindex", "0");
    expect(pre).toHaveAttribute("data-theme", "dark");
    expect(pre).toHaveClass("bg-bg", "text-text", "border-border", "rounded-lg", "overflow-x-auto");
    expect(pre.querySelector("code")).toHaveTextContent("se auth se run");
    const prompt = pre.querySelector('[aria-hidden="true"]');
    expect(prompt).toHaveTextContent("$");
    expect(prompt).toHaveClass("select-none");
    expect(screen.getByRole("button", { name: "Copy command" })).toBeInTheDocument();
  });

  it("offers a named keyboard region and wraps when requested", () => {
    render(<TerminalBlock wrap>long command</TerminalBlock>);
    const region = screen.getByRole("region", { name: "Terminal command" });
    expect(region).toHaveAttribute("tabindex", "0");
    expect(region).toHaveClass("whitespace-pre-wrap", "[overflow-wrap:anywhere]");
  });

  it("omits a prompt for ordinary text", () => {
    const { container } = render(<TerminalBlock>output</TerminalBlock>);
    expect(container.querySelector('[aria-hidden="true"]')).toBeNull();
  });
});
