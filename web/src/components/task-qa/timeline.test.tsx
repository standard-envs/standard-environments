import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { QaTurn } from "@/data/task-qa-client";
import { TurnView } from "./timeline";

/** A finished turn, as the session read returns it. */
const turn: QaTurn = {
  turn_id: "turn",
  status: "succeeded",
  message: "Build it",
  answer: "Built.",
  evidence: [],
  usage: {},
  feedback: null,
  context_revision: 1,
};

describe("TurnView", () => {
  it("keeps the feedback buttons in a chat with no evidence", () => {
    const onFeedback = vi.fn();
    render(<TurnView turn={turn} onFeedback={onFeedback} sources={false} />);

    screen.getByRole("button", { name: "Useful" }).click();

    expect(onFeedback).toHaveBeenCalledWith("positive");
    expect(screen.getByRole("button", { name: "Needs work" })).toBeInTheDocument();
    expect(screen.queryByText(/Sources/)).not.toBeInTheDocument();
  });

  it("shows Useful and Needs work outside collapsed Sources beneath an assistant answer", () => {
    const onFeedback = vi.fn();
    render(<TurnView turn={{ ...turn, evidence: [{ path: "trials/t1.json" }] }} onFeedback={onFeedback} />);

    const sources = screen.getByText("Sources · 1").closest("details")!;
    expect(sources.open).toBe(false);
    const useful = screen.getByRole("button", { name: "Useful" });
    const needsWork = screen.getByRole("button", { name: "Needs work" });
    expect(useful.closest("details")).toBeNull();
    expect(needsWork.closest("details")).toBeNull();

    useful.click();
    needsWork.click();
    expect(onFeedback).toHaveBeenNthCalledWith(1, "positive");
    expect(onFeedback).toHaveBeenNthCalledWith(2, "negative");
  });

  it("gives feedback the shared small-button height and marks the chosen one pressed", () => {
    render(<TurnView turn={{ ...turn, feedback: "negative" }} onFeedback={vi.fn()} />);

    const useful = screen.getByRole("button", { name: "Useful", pressed: false });
    const needsWork = screen.getByRole("button", { name: "Needs work", pressed: true });
    for (const button of [useful, needsWork]) expect(button).toHaveClass("h-6");
  });

  it("hides sources and feedback while an assistant turn is still running", () => {
    render(<TurnView turn={{ ...turn, status: "running", evidence: [{ path: "trials/t1.json" }] }} onFeedback={vi.fn()} />);

    expect(screen.queryByText(/Sources/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Useful" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Needs work" })).not.toBeInTheDocument();
  });
});
