import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroApiKeyRun, ZeroApiKeyRuns } from "@/lib/zero-reads";

import { ApiKeyRuns } from "./api-key-runs";

const mock = vi.hoisted(() => ({ read: vi.fn(), callsMounted: vi.fn(), callsUnmounted: vi.fn() }));
vi.mock("@/lib/zero-reads", () => ({ useZeroApiKeyRuns: mock.read }));
vi.mock("./api-key-run-calls", () => ({
  ApiKeyRunCalls: function StubCalls({ userId, prefix, runId }: { userId: string; prefix: string; runId: string }) {
    return <p>calls:{userId}:{prefix}:{runId}</p>;
  },
}));

/** A stored run summary, including counts of calls whose usage was measured. */
function run(overrides: Partial<ZeroApiKeyRun> = {}): ZeroApiKeyRun {
  return { userId: "alice", seKeyPrefix: "one", runId: "session-one", hasSession: true, callCount: 2,
    promptTokens: 5, promptTokensKnown: 1, completionTokens: 0, completionTokensKnown: 2,
    cacheReadTokens: 0, cacheReadTokensKnown: 0, cacheWriteTokens: 3, cacheWriteTokensKnown: 2,
    costUsd: 0.0012, costUsdKnown: 2, startedAt: null, endedAt: null, ...overrides };
}

/** The owned active-key anchor returned by the named query. */
function anchor(runs: readonly ZeroApiKeyRun[]): ZeroApiKeyRuns {
  return { userId: "alice", prefix: "one", label: "laptop", workflowId: null, createdAt: 1, lastUsedAt: null, expiresAt: null, revokedAt: null, runs };
}

beforeEach(() => { mock.read.mockReset(); mock.read.mockReturnValue(anchor([run()])); });

it("shows measured, partially known and unknown usage with the existing USD precision", () => {
  render(<ApiKeyRuns prefix="one" />);
  const row = screen.getByRole("row", { name: /session-one/ });
  expect(within(row).getByText("5 known (1/2 calls)")).toBeInTheDocument();
  expect(within(row).getByText("Unknown")).toBeInTheDocument();
  expect(within(row).getByText("0")).toBeInTheDocument();
  expect(within(row).getByText("$0.0012")).toBeInTheDocument();
  for (const name of ["Input tokens", "Output tokens", "Cache read tokens", "Cache write tokens"]) {
    expect(screen.getByRole("columnheader", { name })).toBeInTheDocument();
  }
});

it("updates live rows and distinguishes missing session and unknown cost from zero", () => {
  const view = render(<ApiKeyRuns prefix="one" />);
  mock.read.mockReturnValue(anchor([run({ runId: "call-one", hasSession: false, callCount: 1, completionTokensKnown: 1, cacheWriteTokensKnown: 1, costUsd: 0, costUsdKnown: 0 })]));
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.queryByText("session-one")).not.toBeInTheDocument();
  expect(screen.getByText("No session")).toBeInTheDocument();
  expect(screen.getAllByText("Unknown")).toHaveLength(2);
  mock.read.mockReturnValue(anchor([run({ costUsd: 0 })]));
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.getByText("$0.0000")).toBeInTheDocument();
  mock.read.mockReturnValue(anchor([run({ costUsdKnown: 1 })]));
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.getByText("$0.0012 known (1/2 calls)")).toBeInTheDocument();
});

it.each([undefined, { zeroReadRevokedAt: 1 }])("clears private rows when unavailable or revoked (%j)", (answer) => {
  const view = render(<ApiKeyRuns prefix="one" />);
  mock.read.mockReturnValue(answer);
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.queryByText("session-one")).not.toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("Runs unavailable.");
});

it("shows pending and empty states", () => {
  mock.read.mockReturnValue(ZERO_PENDING);
  const view = render(<ApiKeyRuns prefix="one" />);
  expect(screen.getByRole("status")).toHaveTextContent("Loading runs…");
  mock.read.mockReturnValue(anchor([]));
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.getByText("No runs recorded.")).toBeInTheDocument();
});

it("pages every row without truncating the stored list and clamps after deletion", () => {
  mock.read.mockReturnValue(anchor(Array.from({ length: 51 }, (_, index) => run({ runId: `run-${index}` }))));
  const view = render(<ApiKeyRuns prefix="one" />);
  expect(screen.getAllByRole("row")).toHaveLength(51);
  expect(screen.queryByText("run-50")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByText("run-50")).toBeInTheDocument();
  expect(screen.getByText("51–51 of 51")).toBeInTheDocument();
  mock.read.mockReturnValue(anchor([run({ runId: "remaining" })]));
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.getByText("remaining")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  mock.read.mockReturnValue(anchor([]));
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.getByText("No runs recorded.")).toBeInTheDocument();
  mock.read.mockReturnValue(anchor(Array.from({ length: 51 }, (_, index) => run({ runId: `new-${index}` }))));
  view.rerender(<ApiKeyRuns prefix="one" />);
  expect(screen.getByText("new-0")).toBeInTheDocument();
  expect(screen.queryByText("new-50")).not.toBeInTheDocument();
});

it("opens one run at a time, switching cleanly between session and no-session runs", () => {
  mock.read.mockReturnValue(anchor([
    run({ runId: "sess-hash", hasSession: true }),
    run({ runId: "nosess-hash", hasSession: false, callCount: 1 }),
  ]));
  render(<ApiKeyRuns prefix="one" />);

  const sessionBtn = screen.getByRole("button", { name: /sess-hash/ });
  expect(sessionBtn).toHaveAttribute("aria-expanded", "false");
  expect(sessionBtn).not.toHaveAttribute("aria-controls");
  expect(screen.queryByText("calls:alice:one:sess-hash")).not.toBeInTheDocument();

  fireEvent.click(sessionBtn);
  expect(sessionBtn).toHaveAttribute("aria-expanded", "true");
  expect(sessionBtn).toHaveAttribute("aria-controls", "run-calls-one-sess-hash");
  expect(screen.getByText("calls:alice:one:sess-hash")).toBeInTheDocument();

  const noSessionBtn = screen.getByRole("button", { name: /No session/ });
  expect(noSessionBtn).not.toHaveAttribute("aria-controls");
  fireEvent.click(noSessionBtn);
  expect(noSessionBtn).toHaveAttribute("aria-expanded", "true");
  expect(noSessionBtn).toHaveAttribute("aria-controls", "run-calls-one-nosess-hash");
  expect(screen.getByText("calls:alice:one:nosess-hash")).toBeInTheDocument();
  expect(sessionBtn).toHaveAttribute("aria-expanded", "false");
  expect(sessionBtn).not.toHaveAttribute("aria-controls");
  expect(screen.queryByText("calls:alice:one:sess-hash")).not.toBeInTheDocument();

  fireEvent.click(noSessionBtn);
  expect(noSessionBtn).toHaveAttribute("aria-expanded", "false");
  expect(noSessionBtn).not.toHaveAttribute("aria-controls");
  expect(screen.queryByText("calls:alice:one:nosess-hash")).not.toBeInTheDocument();
});
