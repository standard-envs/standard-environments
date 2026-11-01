import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { JudgeControls } from "@/components/run-setup";
import { LISTING_DEADLINE_MS, LISTING_POLL_MS } from "@/lib/harness-versions";
import * as api from "./client";
import type { JudgeSourceCatalog } from "./client";
import { queryKeys, useJudgeCatalog } from "./hooks";
import { judgeConfigurationRefusal } from "./run-setup";

const pending: JudgeSourceCatalog = {
  id: "claude-code",
  label: "Claude Code",
  state: "unavailable",
  reason: "listing",
  models: [],
  credentialProvider: "anthropic",
  credentialRequired: true,
};
const live: JudgeSourceCatalog = {
  ...pending,
  state: "live",
  reason: undefined,
  models: [{ slug: "claude-sonnet-5-5", efforts: [] }],
};

/** A fresh query client for each mounted judge observer. */
function fixture(credentialId = "key-1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  /** Provide the isolated cache to the real hook. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  const view = renderHook(({ credential }) => useJudgeCatalog("contributor", credential), {
    initialProps: { credential: credentialId }, wrapper: Wrapper,
  });
  return { ...view, client };
}

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

it("polls a fresh judge credential until its own stored models arrive, then stops", async () => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValueOnce([pending]).mockResolvedValue([live]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(view.result.current.data?.[0].reason).toBe("listing");
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_POLL_MS + 1); });
  expect(view.result.current.data?.[0].models).toEqual(live.models);
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_POLL_MS * 3); });
  expect(fetch).toHaveBeenCalledTimes(2);
  view.unmount(); view.client.clear();
});

it.each(["credential_unusable", "provider_unavailable"])("stops polling a terminal provider result: %s", async (reason) => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValueOnce([pending]).mockResolvedValue([{ ...pending, reason }]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_POLL_MS * 3); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(view.result.current.data?.[0].reason).toBe(reason);
  view.unmount(); view.client.clear();
});

it("stops polling after a request error and resumes on explicit retry", async () => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValueOnce([pending]).mockRejectedValueOnce(new Error("offline")).mockResolvedValue([live]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_POLL_MS * 3); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(view.result.current.error?.message).toBe("offline");
  await act(async () => { await view.result.current.refetch(); });
  expect(view.result.current.data?.[0].state).toBe("live");
  view.unmount(); view.client.clear();
});

it("bounds listing waits and resets them for retry and a changed credential", async () => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([pending]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_DEADLINE_MS); });
  expect(view.result.current.data?.[0].listingWait?.stalled).toBe(true);
  expect(view.client.getQueryData<JudgeSourceCatalog[]>(queryKeys.judgeCatalog("contributor", "key-1"))?.[0].listingWait).toBeUndefined();
  const count = fetch.mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_POLL_MS * 3); });
  expect(fetch).toHaveBeenCalledTimes(count);
  await act(async () => { await view.result.current.refetch(); });
  expect(view.result.current.data?.[0].listingWait?.stalled).toBe(false);
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_POLL_MS + 1); });
  expect(fetch).toHaveBeenCalledTimes(count + 2);
  view.rerender({ credential: "key-2" });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(view.result.current.data?.[0].listingWait?.stalled).toBe(false);
  expect(fetch.mock.calls.at(-1)?.[1]).toBe("key-2");
  view.rerender({ credential: "key-1" });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(view.result.current.data?.[0].listingWait?.stalled).toBe(false);
  view.unmount(); view.client.clear();
});

it.each([false, true])("shows a queued judge as waiting with retry, preserving its model (%s)", (stalled) => {
  const source = { ...pending, listingWait: { since: 0, stalled } };
  const retry = vi.fn();
  render(<JudgeControls judgeCredentialId="key-1" onPickJudgeCredential={vi.fn()} judgeBackend="claude-code"
    onPickJudgeBackend={vi.fn()} judgeModel="claude-sonnet-5-5" onPickJudgeModel={vi.fn()}
    judgeEffort="" onPickJudgeEffort={vi.fn()} judgeChoices={[]} judgeSources={[source]} onRetryJudgeCatalog={retry} />);
  expect(screen.queryByText(/catalog unavailable/)).not.toBeInTheDocument();
  expect(screen.getByText(stalled ? /has not listed this sign-in/ : /Listing judge models/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Retry judge catalog" }));
  expect(retry).toHaveBeenCalledOnce();
  expect(judgeConfigurationRefusal([source], "claude-code", "claude-sonnet-5-5", "", "key-1")).toMatch(stalled ? /Retry the judge catalog/ : /Wait for the judge models/);
});

it("always asks for a judge model, since a CLI's default is one no record can name", () => {
  expect(judgeConfigurationRefusal([live], "claude-code", "", "", "key-1")).toBe("Choose a judge model.");
  render(<JudgeControls judgeCredentialId="key-1" onPickJudgeCredential={vi.fn()} judgeBackend="claude-code"
    onPickJudgeBackend={vi.fn()} judgeModel="" onPickJudgeModel={vi.fn()}
    judgeEffort="" onPickJudgeEffort={vi.fn()} judgeChoices={[]} judgeSources={[live]} onRetryJudgeCatalog={vi.fn()} />);
  expect(screen.getByRole("option", { name: "choose a judge model…" })).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: /CLI default model/ })).not.toBeInTheDocument();
});

it("blocks a terminal unavailable judge catalog before claiming the model disappeared", () => {
  expect(judgeConfigurationRefusal([{ ...pending, reason: "credential_unusable" }], "claude-code", "claude-sonnet-5-5", "", "key-1")).toMatch(/judge catalog is unavailable/);
  expect(judgeConfigurationRefusal([live], "claude-code", "missing", "", "key-1")).toBe("The selected judge model is no longer available.");
});

it.each(["credential_unusable", "provider_unavailable", "listing_timed_out"])("offers no ineffective catalog retry for a persisted terminal failure: %s", (reason) => {
  const source = { ...pending, reason };
  render(<JudgeControls judgeCredentialId="key-1" onPickJudgeCredential={vi.fn()} judgeBackend="claude-code"
    onPickJudgeBackend={vi.fn()} judgeModel="claude-sonnet-5-5" onPickJudgeModel={vi.fn()}
    judgeEffort="" onPickJudgeEffort={vi.fn()} judgeChoices={[]} judgeSources={[source]} onRetryJudgeCatalog={vi.fn()} />);
  expect(screen.getByText(`catalog unavailable — ${reason}`)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Retry judge catalog" })).not.toBeInTheDocument();
  expect(judgeConfigurationRefusal([source], "claude-code", "claude-sonnet-5-5", "", "key-1")).toBe("The judge catalog is unavailable.");
});
