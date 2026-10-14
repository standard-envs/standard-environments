import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";

import { AnalysisDeleteMenu, deletionQuestion } from "./analysis-delete";

const ID = "8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10";

/** A finished run-group analysis as the analyses list reads it. */
function analysis(fields: Partial<analysesApi.Analysis> = {}): analysesApi.Analysis {
  return {
    analysisId: ID, targetKind: "run_group", roundId: null, roundRevision: null, currentRevision: null, stale: false,
    groupId: "11111111-1111-4111-8111-111111111111", jobIds: [], status: "ready", agent: "codex", error: null,
    canCancel: false, canDelete: true, tokens: null, fileCount: 3, producer: "run-analysis@0.4.1", model: null,
    author: "Ada", createdAt: "2026-10-14T01:00:00Z", ...fields,
  };
}

/** Mount the menu with its own query state. */
function mount(row: analysesApi.Analysis, onDeleted?: () => void) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><AnalysisDeleteMenu analysis={row} onDeleted={onDeleted} /></QueryClientProvider>);
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

// Review (PR 928), shown invalid: it() callbacks carry no docstring; the test name is its description, as in every web test.
it("says what goes and which follow-ups keep their report", () => {
  expect(deletionQuestion({ previewToken: "t", comparisons: 0, clearedFollowups: 0 })).toBe("Delete this analysis?");
  expect(deletionQuestion({ previewToken: "t", comparisons: 2, clearedFollowups: 1 }))
    .toBe("Delete this analysis and the 2 comparisons built on it? 1 follow-up keeps its report.");
  expect(deletionQuestion({ previewToken: "t", comparisons: 1, clearedFollowups: 3 }))
    .toBe("Delete this analysis and the 1 comparison built on it? 3 follow-ups keep their report.");
});

it("shows no menu for an analysis the viewer may not delete", () => {
  mount(analysis({ canDelete: false }));
  expect(screen.queryByRole("button", { name: /Actions for analysis/ })).not.toBeInTheDocument();
});

it("previews, then deletes on confirm and tells the caller", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "previewAnalysisDeletion").mockResolvedValue({ previewToken: "t", comparisons: 0, clearedFollowups: 0 });
  const remove = vi.spyOn(analysesApi, "deleteAnalysis").mockResolvedValue([ID]);
  const onDeleted = vi.fn();
  mount(analysis(), onDeleted);

  await user.click(screen.getByRole("button", { name: `Actions for analysis ${ID.slice(0, 8)}` }));
  await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
  await user.click(await screen.findByRole("button", { name: "Delete analysis" }));

  expect(remove).toHaveBeenCalledWith(ID, "t");
  expect(onDeleted).toHaveBeenCalledOnce();
  expect(onDeleted).toHaveBeenCalledWith([ID]);
});

it("keeps the analysis when the viewer chooses Keep", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "previewAnalysisDeletion").mockResolvedValue({ previewToken: "t", comparisons: 0, clearedFollowups: 0 });
  const remove = vi.spyOn(analysesApi, "deleteAnalysis");
  mount(analysis());

  await user.click(screen.getByRole("button", { name: /Actions for analysis/ }));
  await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
  await user.click(await screen.findByRole("button", { name: "Keep" }));

  expect(remove).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: /Actions for analysis/ })).toBeInTheDocument();
});

it("shows the server's refusal", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "previewAnalysisDeletion").mockRejectedValue(
    new analysesApi.AnalysisLaunchError("another user's comparison is built on this analysis", "forbidden"),
  );
  mount(analysis());

  await user.click(screen.getByRole("button", { name: /Actions for analysis/ }));
  await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("another user's comparison is built on this analysis");
});


it("shows a stale confirmation refusal without notifying the caller", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "previewAnalysisDeletion").mockResolvedValue({ previewToken: "old", comparisons: 0, clearedFollowups: 0 });
  const remove = vi.spyOn(analysesApi, "deleteAnalysis").mockRejectedValue(
    new analysesApi.AnalysisLaunchError("what this delete removes has changed; preview it again", "stale"),
  );
  const onDeleted = vi.fn();
  mount(analysis(), onDeleted);

  await user.click(screen.getByRole("button", { name: /Actions for analysis/ }));
  await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
  await user.click(await screen.findByRole("button", { name: "Delete analysis" }));

  expect(remove).toHaveBeenCalledWith(ID, "old");
  expect(await screen.findByRole("alert")).toHaveTextContent("what this delete removes has changed; preview it again");
  expect(onDeleted).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "Delete analysis" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Actions for analysis/ })).toBeEnabled();
});
