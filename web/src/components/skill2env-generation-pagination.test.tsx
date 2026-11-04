import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as skillApi from "@/data/skill2env-client";
import { emitChange, streamSubjects } from "@/lib/live-events.test-support";
import { defaultMocks, generation, renderSection } from "./skill2env-feedback.test-support";

const newest = Array.from({ length: 50 }, (_, index) => ({
  ...generation,
  generation_id: `new-${index}`,
  status: "succeeded",
  source: { ...generation.source, name: `Conversion ${index + 1}` },
}));
const older = {
  ...generation,
  generation_id: "older-generation",
  source: { ...generation.source, name: "Older conversion" },
};

beforeEach(() => {
  defaultMocks();
  vi.mocked(skillApi.fetchSkillGenerations).mockRestore();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("loads retained history beyond 50 and re-reads an older active conversion on its change while collapsed", async () => {
  let olderReads = 0;
  const fetch = vi.fn().mockImplementation(async (url: string) => {
    const offset = Number(new URL(url, "http://localhost").searchParams.get("offset"));
    const items = offset === 0 ? newest : [{
      ...older,
      status: ++olderReads === 1 ? "running" : "succeeded",
    }];
    return new Response(JSON.stringify({ items, total: 51, offset, limit: 50 }));
  });
  vi.stubGlobal("fetch", fetch);
  vi.useFakeTimers({ shouldAdvanceTime: true });
  renderSection();
  await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  expect(await screen.findByRole("heading", { name: "Conversion 50" })).toBeVisible();
  expect(screen.queryByRole("heading", { name: "Older conversion" })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Load more conversions" }));
  expect(await screen.findByRole("heading", { name: "Older conversion" })).toBeVisible();
  expect(await screen.findByText("You already have an active conversion.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Load more conversions" })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Close Skill2Env" }));
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(olderReads).toBe(1);
  expect(streamSubjects()).toEqual([`job:${older.job_id}`, "skill2env:owner"]);
  await act(async () => { emitChange(["skill2env:owner"]); });
  await waitFor(() => expect(olderReads).toBe(2));
  await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  expect(screen.getByRole("heading", { name: "Older conversion" })).toBeVisible();
  expect(screen.queryByText("You already have an active conversion.")).not.toBeInTheDocument();
  const reads = fetch.mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(fetch).toHaveBeenCalledTimes(reads);
  expect(streamSubjects()).toEqual([]);
});

it("preserves loaded conversions when the next page fails and retries that page", async () => {
  let olderReads = 0;
  const fetch = vi.fn().mockImplementation(async (url: string) => {
    const offset = Number(new URL(url, "http://localhost").searchParams.get("offset"));
    if (offset === 50 && ++olderReads === 1) {
      return new Response('{"detail":"History temporarily unavailable"}', { status: 503 });
    }
    return new Response(JSON.stringify({
      items: offset === 0 ? newest : [{ ...older, status: "succeeded" }],
      total: 51, offset, limit: 50,
    }));
  });
  vi.stubGlobal("fetch", fetch);
  renderSection();
  await userEvent.click(screen.getByRole("button", { name: "Open Skill2Env" }));
  await screen.findByRole("heading", { name: "Conversion 50" });
  await userEvent.click(screen.getByRole("button", { name: "Load more conversions" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your conversions.");
  expect(screen.getByRole("heading", { name: "Conversion 50" })).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Load more conversions" }));
  expect(await screen.findByRole("heading", { name: "Older conversion" })).toBeVisible();
  expect(olderReads).toBe(2);
  expect(screen.getAllByRole("heading", { name: "Conversion 50" })).toHaveLength(1);
});
