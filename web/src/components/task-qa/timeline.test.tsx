import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { QaTurn } from "@/data/task-qa-client";
import { TurnView } from "./timeline";

/** A finished turn, as the session read returns it. */
const turn = {
  turn_id: "turn",
  status: "succeeded",
  message: "Build it",
  answer: "Built.",
  evidence: [],
  usage: {},
  feedback: null,
  context_revision: 1,
} as unknown as QaTurn;

describe("TurnView", () => {
  it("keeps the feedback buttons in a chat with no evidence", () => {
    const onFeedback = vi.fn();
    render(<TurnView turn={turn} onFeedback={onFeedback} sources={false} />);

    screen.getByRole("button", { name: "Useful" }).click();

    expect(onFeedback).toHaveBeenCalledWith("positive");
    expect(screen.getByRole("button", { name: "Needs work" })).toBeInTheDocument();
    expect(screen.queryByText(/Sources/)).not.toBeInTheDocument();
  });
});
