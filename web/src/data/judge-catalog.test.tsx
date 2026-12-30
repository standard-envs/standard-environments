import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { JudgeControls, useJudgeSetup } from "@/components/run-setup";
import type { AgentRosterEntry } from "@/contracts";
import { JUDGE_SOURCE_LEVELS } from "@/data/judge-source-levels.fixture";
import { LISTING_DEADLINE_MS } from "@/lib/harness-versions";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import * as api from "./client";
import type { JudgeSourceCatalog } from "./client";
import { queryKeys, useAgentRoster, useJudgeCatalog, usePickerRoster, useVault } from "./hooks";
import { judgeConfigurationRefusal } from "./run-setup";

const pending: JudgeSourceCatalog = {
  id: "claude-code",
  label: "Claude Code",
  state: "unavailable",
  reason: "listing",
  models: [],
  credentialProvider: "anthropic",
  credentialKinds: ["oauth_subscription", "api_key"],
  credentialRequired: true,
};
const live: JudgeSourceCatalog = {
  ...pending,
  state: "live",
  reason: undefined,
  models: [{ slug: "claude-sonnet-5-5", efforts: [] }],
};

/** A fresh query client and live stream for each mounted judge observer. */
function fixture(credentialId = "key-1") {
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(({ credential }) => useJudgeCatalog("contributor", credential), {
    initialProps: { credential: credentialId }, wrapper: Wrapper,
  });
  return { ...view, client };
}

beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it("re-reads a fresh judge credential when its listing is stored, never on a timer", async () => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValueOnce([pending]).mockResolvedValue([live]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(view.result.current.data?.[0].reason).toBe("listing");
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(streamSubjects()).toEqual(["credentials:contributor", "endpoints:contributor", "listings:contributor", "platform_models"]);
  await act(async () => { emitChange(["listings:contributor"]); await vi.advanceTimersByTimeAsync(1); });
  expect(view.result.current.data?.[0].models).toEqual(live.models);
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(streamSubjects()).toEqual(["credentials:contributor", "endpoints:contributor", "platform_models"]);
  view.unmount(); view.client.clear();
});

it.each(["credential_unusable", "provider_unavailable"])("stops waiting on a terminal provider result: %s", async (reason) => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValueOnce([pending]).mockResolvedValue([{ ...pending, reason }]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { emitChange(["listings:contributor"]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(view.result.current.data?.[0].reason).toBe(reason);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(streamSubjects()).toEqual(["credentials:contributor", "endpoints:contributor", "platform_models"]);
  view.unmount(); view.client.clear();
});

it("keeps waiting through a failed re-read and recovers on explicit retry", async () => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValueOnce([pending]).mockRejectedValueOnce(new Error("offline")).mockResolvedValue([live]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { emitChange(["listings:contributor"]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(view.result.current.error?.message).toBe("offline");
  await act(async () => { await view.result.current.refetch(); });
  expect(view.result.current.data?.[0].state).toBe("live");
  view.unmount(); view.client.clear();
});

it("bounds listing waits and resets them for retry and a changed credential", async () => {
  const fetch = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([pending]);
  const view = fixture();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_DEADLINE_MS); });
  expect(view.result.current.data?.[0].listingWait?.stalled).toBe(true);
  expect(view.client.getQueryData<JudgeSourceCatalog[]>(queryKeys.judgeCatalog("contributor", "key-1"))?.[0].listingWait).toBeUndefined();
  // A stalled wait hears nothing more until the viewer retries.
  expect(streamSubjects()).toEqual(["credentials:contributor", "endpoints:contributor", "platform_models"]);
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => { await view.result.current.refetch(); });
  expect(view.result.current.data?.[0].listingWait?.stalled).toBe(false);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(streamSubjects()).toEqual(["credentials:contributor", "endpoints:contributor", "listings:contributor", "platform_models"]);
  expect(fetch).toHaveBeenCalledTimes(2);
  // The stream reopened to add listings:, so confirm readiness on the new stream.
  await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
  view.rerender({ credential: "key-2" });
  // Switching off a pending credential drops listings: and reopens the stream.
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); });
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
  expect(screen.getByText(stalled ? /has not listed this credential/ : /Listing judge models/)).toBeVisible();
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

it("shows a campaign's fixed judge model though this viewer's catalog cannot list it", () => {
  const source = { ...pending, reason: "credential_unusable" };
  render(<JudgeControls judgeCredentialId="" onPickJudgeCredential={vi.fn()} judgeBackend="claude-code"
    onPickJudgeBackend={vi.fn()} judgeModel="claude-sonnet-5-5" onPickJudgeModel={vi.fn()}
    judgeEffort="" onPickJudgeEffort={vi.fn()} judgeChoices={[]} judgeSources={[source]} judgeLocked />);
  const model = screen.getByRole("combobox", { name: /judge model/ });
  expect(model).toHaveValue("claude-sonnet-5-5");
  expect(model).toBeDisabled();
});

const levelled: JudgeSourceCatalog = { ...live, ...JUDGE_SOURCE_LEVELS["claude-code"] };

it("admits a claude-code level its model lists none of, and refuses one its row lacks", () => {
  expect(judgeConfigurationRefusal([levelled], "claude-code", "claude-sonnet-5-5", "high", "key-1")).toBeNull();
  expect(judgeConfigurationRefusal([levelled], "claude-code", "claude-sonnet-5-5", "ultra", "key-1"))
    .toBe("The selected judge effort is no longer available.");
});

it("reports the judge level the control shows: the catalog's default until one is picked", async () => {
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([{ ...levelled, defaultEffort: "high" }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue({} as Awaited<ReturnType<typeof api.fetchCredentialOptions>>);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => useJudgeSetup("contributor"), { wrapper: Wrapper });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); });
  act(() => { view.result.current.pickJudgeBackend("claude-code"); });
  act(() => { view.result.current.pickJudgeModel("claude-sonnet-5-5"); });
  expect(view.result.current.judgeEffort).toBe("high");
  act(() => { view.result.current.setJudgeEffort("low"); });
  expect(view.result.current.judgeEffort).toBe("low");
  view.unmount(); client.clear();
});

it("re-reads the judge catalog and the roster when a self-hosted re-probe is stored", async () => {
  // The re-probe runs beside the read (2026-11-14), so its stored result arrives as an event.
  const judges = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([live]);
  const roster = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => [useJudgeCatalog("contributor"), useAgentRoster("contributor")], { wrapper: Wrapper });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); await vi.advanceTimersByTimeAsync(1); });
  expect(judges).toHaveBeenCalledTimes(1);
  // useAgentRoster is not gated on stream ready yet, so ready triggers a catch-up re-read.
  expect(roster).toHaveBeenCalledTimes(2);
  expect(streamSubjects()).toEqual(["credentials:contributor", "endpoints:contributor", "platform_models"]);
  await act(async () => { emitChange(["endpoints:contributor"]); await vi.advanceTimersByTimeAsync(1); });
  expect(judges).toHaveBeenCalledTimes(2);
  expect(roster).toHaveBeenCalledTimes(3);
  view.unmount(); client.clear();
});

it("re-reads a passive same-owner roster and judge catalog on its credential event only", async () => {
  /** One available agent in the roster response. */
  const rosterResult = (name: string) => ({
    verdicts: [{
      name,
      state: "available" as const,
      credentialKinds: [],
      routing: {
        classification: "subscription-cli" as const,
        acceptedProviders: [],
        credentialChannel: "undetermined" as const,
        evidenceFreshness: "unavailable" as const,
      },
    }],
    unreadable: [],
  });
  const roster = vi.spyOn(api, "fetchAgentVerdicts")
    .mockResolvedValueOnce(rosterResult("old-agent"))
    // useAgentRoster is not gated on stream ready yet, so ready consumes one catch-up read.
    .mockResolvedValueOnce(rosterResult("old-agent"))
    .mockResolvedValueOnce(rosterResult("fresh-agent"));
  const judges = vi.spyOn(api, "fetchJudgeCatalog")
    .mockResolvedValueOnce([{ ...live, models: [{ slug: "old-model", efforts: [] }] }])
    .mockResolvedValueOnce([{ ...live, models: [{ slug: "fresh-model", efforts: [] }] }]);
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => ({
    roster: useAgentRoster("contributor"),
    judges: useJudgeCatalog("contributor"),
  }), { wrapper: Wrapper });

  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); await vi.advanceTimersByTimeAsync(1); });
    expect(roster).toHaveBeenCalledTimes(2);
    expect(judges).toHaveBeenCalledTimes(1);
    expect(view.result.current.roster.data?.verdicts[0]?.name).toBe("old-agent");
    expect(view.result.current.judges.data?.[0]?.models[0]?.slug).toBe("old-model");

    await act(async () => {
      emitChange(["credentials:another-user"]);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(roster).toHaveBeenCalledTimes(2);
    expect(judges).toHaveBeenCalledTimes(1);
    expect(view.result.current.roster.data?.verdicts[0]?.name).toBe("old-agent");
    expect(view.result.current.judges.data?.[0]?.models[0]?.slug).toBe("old-model");

    await act(async () => {
      emitChange(["credentials:contributor"]);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(judges).toHaveBeenCalledTimes(2);
    expect(roster).toHaveBeenCalledTimes(3);
    expect(view.result.current.roster.data?.verdicts[0]?.name).toBe("fresh-agent");
    expect(view.result.current.judges.data?.[0]?.models[0]?.slug).toBe("fresh-model");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("refreshes selected agent and judge models when their credential changes", async () => {
  vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  /** A model row belonging to the selected credential. */
  const agentRow = (choice: string): AgentRosterEntry => ({
    name: "codex", state: "available" as const, credentialKinds: ["oauth_subscription", "api_key"],
    routing: { classification: "subscription-cli", acceptedProviders: [], credentialChannel: "undetermined", evidenceFreshness: "fresh" },
    modelCatalog: { state: "credential_derived" as const, choices: [choice] },
    satisfyingCredentialId: "key-1",
  });
  const agents = vi.spyOn(api, "fetchAgentModels")
    .mockResolvedValueOnce(agentRow("old-agent-model"))
    // usePickerRoster is not gated on stream ready yet, so ready consumes one catch-up read.
    .mockResolvedValueOnce(agentRow("old-agent-model"))
    .mockResolvedValueOnce(agentRow("new-agent-model"));
  const judges = vi.spyOn(api, "fetchJudgeCatalog")
    .mockResolvedValueOnce([{ ...live, models: [{ slug: "old-judge-model", efforts: [] }] }])
    .mockResolvedValueOnce([{ ...live, models: [{ slug: "new-judge-model", efforts: [] }] }]);
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => ({
    agents: usePickerRoster("contributor", [{ harness: "codex", credentialId: "key-1" }]),
    judges: useJudgeCatalog("contributor", "key-1"),
  }), { wrapper: Wrapper });
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.agents.rows.get("codex")?.modelCatalog.choices).toEqual(["old-agent-model"]);
    expect(view.result.current.judges.data?.[0]?.models[0]?.slug).toBe("old-judge-model");
    expect(agents.mock.calls[0]?.[4]).toEqual(["key-1"]);
    expect(judges.mock.calls[0]?.[1]).toBe("key-1");
    await act(async () => { emitChange(["credentials:contributor"]); await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.agents.rows.get("codex")?.modelCatalog.choices).toEqual(["new-agent-model"]);
    expect(view.result.current.judges.data?.[0]?.models[0]?.slug).toBe("new-judge-model");
    expect(agents).toHaveBeenCalledTimes(3);
    expect(judges).toHaveBeenCalledTimes(2);
    expect(agents.mock.calls[2]?.[4]).toEqual(["key-1"]);
    expect(judges.mock.calls[1]?.[1]).toBe("key-1");
  } finally {
    view.unmount();
    client.clear();
  }
});

it("re-reads the judge catalog and the roster when a platform listing refresh lands", async () => {
  // The refresh runs after the read answered with the old rows (Devin, PR 1906).
  const judges = vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([live]);
  const roster = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => [useJudgeCatalog("contributor"), useAgentRoster("contributor")], { wrapper: Wrapper });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); await vi.advanceTimersByTimeAsync(1); });
  expect(judges).toHaveBeenCalledTimes(1);
  // useAgentRoster is not gated on stream ready yet, so ready triggers a catch-up re-read.
  expect(roster).toHaveBeenCalledTimes(2);
  await act(async () => { emitChange(["platform_models"]); await vi.advanceTimersByTimeAsync(1); });
  expect(judges).toHaveBeenCalledTimes(2);
  expect(roster).toHaveBeenCalledTimes(3);
  view.unmount(); client.clear();
});

it("re-reads the settings vault's roster on an endpoint or platform listing event", async () => {
  // The vault builds its roster query itself, not through useAgentRoster (Codex, PR 1906).
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const roster = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => useVault("contributor", { agentRoster: true }), { wrapper: Wrapper });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(roster).toHaveBeenCalledTimes(1);
  await act(async () => { emitChange(["endpoints:contributor"]); await vi.advanceTimersByTimeAsync(1); });
  expect(roster).toHaveBeenCalledTimes(2);
  await act(async () => { emitChange(["platform_models"]); await vi.advanceTimersByTimeAsync(1); });
  expect(roster).toHaveBeenCalledTimes(3);
  view.unmount(); client.clear();
});

it("holds the first judge catalog read until stream ready so a 600 ms open fires one GET", async () => {
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const start = Date.now();
  const calls: number[] = [];
  const judges = vi.spyOn(api, "fetchJudgeCatalog").mockImplementation(() => {
    calls.push(Date.now() - start);
    return new Promise((resolve) => {
      setTimeout(() => resolve([live]), 600);
    });
  });
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => useJudgeSetup("contributor"), { wrapper: Wrapper });
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(view.result.current.judgeCatalogLoading).toBe(true);
    expect(view.result.current.judgeCatalogRefusal).toBe("Wait for the judge catalog to load.");
    expect(judges).toHaveBeenCalledTimes(0);

    await act(async () => { await vi.advanceTimersByTimeAsync(70); markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(judges).toHaveBeenCalledTimes(1);
    expect(calls[0]).toBeGreaterThanOrEqual(170);
    expect(view.result.current.judgeCatalogLoading).toBe(true);
    expect(view.result.current.judgeCatalogRefusal).toBe("Wait for the judge catalog to load.");

    await act(async () => { await vi.advanceTimersByTimeAsync(650); });
    expect(judges).toHaveBeenCalledTimes(1);
    expect(view.result.current.judgeCatalogLoading).toBe(false);
    expect(view.result.current.judgeCatalogRefusal).toBeNull();
    expect(view.result.current.judgeSources[0]?.models).toEqual(live.models);

    await act(async () => { emitChange(["endpoints:contributor"]); await vi.advanceTimersByTimeAsync(650); });
    expect(judges).toHaveBeenCalledTimes(2);
    await act(async () => { emitChange(["credentials:contributor"]); await vi.advanceTimersByTimeAsync(650); });
    expect(judges).toHaveBeenCalledTimes(3);
    await act(async () => { emitChange(["platform_models"]); await vi.advanceTimersByTimeAsync(650); });
    expect(judges).toHaveBeenCalledTimes(4);
  } finally {
    view.unmount();
    client.clear();
  }
});

it("reports loading while a picked credential catalog waits for stream ready and while retrying an error", async () => {
  const usable = {
    id: "key-1",
    provider: "anthropic",
    kind: "api_key" as const,
    label: "Key 1",
    usable: true,
    createdAt: "2026-01-01T00:00:00Z",
    updatedAt: "2026-01-01T00:00:00Z",
    lastFour: "1234",
    status: "active" as const,
  };
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([usable] as unknown as Awaited<ReturnType<typeof api.fetchCredentials>>);
  vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  let resolveRetry: ((rows: JudgeSourceCatalog[]) => void) | undefined;
  const judges = vi.spyOn(api, "fetchJudgeCatalog")
    .mockRejectedValueOnce(new Error("boom"))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveRetry = resolve; }))
    .mockResolvedValue([live]);
  const { client, Wrapper } = liveWrapper();
  const view = renderHook(() => useJudgeSetup("contributor"), { wrapper: Wrapper });
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(1); markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(judges).toHaveBeenCalledTimes(1);
    expect(view.result.current.judgeCatalogLoading).toBe(false);
    expect(view.result.current.judgeCatalogError?.message).toBe("boom");
    expect(view.result.current.judgeCatalogRefusal).toBe("Retry the judge catalog before launching.");

    let retryPromise: Promise<unknown> | undefined;
    await act(async () => {
      retryPromise = view.result.current.retryJudgeCatalog();
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(view.result.current.judgeCatalogLoading).toBe(true);
    expect(view.result.current.judgeCatalogRefusal).toBe("Wait for the judge catalog to load.");

    await act(async () => {
      resolveRetry?.([live]);
      await retryPromise;
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(view.result.current.judgeCatalogLoading).toBe(false);
    expect(view.result.current.judgeCatalogRefusal).toBeNull();

    // Selecting the backend picks key-1, whose first cold read starts only after its microtask/ready release.
    act(() => { view.result.current.pickJudgeBackend("claude-code"); });
    expect(view.result.current.judgeCredentialId).toBe("key-1");
    expect(view.result.current.judgeCatalogLoading).toBe(true);
    expect(view.result.current.judgeCatalogRefusal).toBe("Wait for the judge catalog to load.");

    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.judgeCatalogLoading).toBe(false);
    expect(view.result.current.judgeCatalogRefusal).toBeNull();
    expect(judges.mock.calls.at(-1)?.[1]).toBe("key-1");
  } finally {
    view.unmount();
    client.clear();
  }
});
