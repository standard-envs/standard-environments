import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { QaTurn } from "@/data/task-qa-client";
import { MarkdownText, messages } from "./transcript";

describe("answer links", () => {
  it("keeps the sort a builder's closing link carries", () => {
    render(<MarkdownText text="[Open it](/benchmarks/custom/id?leaderboard_sort=completion:asc)" />);

    expect(screen.getByRole("link", { name: "Open it" })).toHaveAttribute(
      "href", "/benchmarks/custom/id?leaderboard_sort=completion:asc",
    );
  });
});

describe("restored failed turns", () => {
  it.each(["", "Partial answer."])(
    "keeps the reason visible with answer %j",
    (answer) => {
      const turn: QaTurn & { error: string } = {
        turn_id: "failed-turn",
        message: "Explain this run",
        answer,
        status: "failed",
        context_revision: 1,
        usage: {},
        evidence: [],
        feedback: null,
        error: "Provider rejected the request; reconnect your account.",
      };
      const assistant = messages([turn])[1];
      expect(assistant.content).toEqual([
        { type: "text", text: expect.stringContaining(turn.error) },
      ]);
      if (answer)
        expect(assistant.content).toEqual([
          { type: "text", text: expect.stringContaining(answer) },
        ]);
      expect(assistant.status).toEqual({ type: "incomplete", reason: "error" });
    },
  );
});

describe("transcript code fences", () => {
  it("styles console fences as terminals and keeps file fences unchanged", () => {
    render(<MarkdownText text={"```console\nse auth\n```\n\n```json\n{}\n```"} />);
    expect(screen.getByText("se auth").closest("pre")).toHaveAttribute("data-theme", "dark");
    expect(screen.getByText("{}").closest("pre")).not.toHaveAttribute("data-theme");
  });
});

describe("streaming transcript", () => {
  it("preserves the code block when text updates", () => {
    const { container, rerender } = render(<MarkdownText text={"```sh\necho hello\n```"} />);
    const pre = container.querySelector("pre");
    rerender(<MarkdownText text={"```sh\necho hello\n```\n\nMore text."} />);
    expect(container.querySelector("pre")).toBe(pre);
  });
});
