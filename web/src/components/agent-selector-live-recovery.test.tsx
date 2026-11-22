import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";
import type { CredentialModelListing } from "@/data/client";
import { verdictOf } from "@/data/roster.test-support";
import { credentialListingRefusal, rosterWithListings } from "@/lib/harness-routing";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { AgentSelector } from "./agent-selector";
import { CREDENTIAL_ID, OTHER_CREDENTIAL_ID, model, openRouterAgent } from "./agent-selector.test-support";

/** A raw successful account route; its provider name does not determine live recovery. */
function accountRow(name: string, credentialId = CREDENTIAL_ID): AgentRosterEntry {
  const base = openRouterAgent(name);
  return {
    ...base,
    credentialProvider: undefined,
    satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined,
    modelCatalog: { state: "gateway_proven", choices: [] },
    modelRoutes: [{ provider: "cheaperinference", credentialId, credentialLabel: "Own key", gateway: "litellm", catalog: base.modelCatalog }],
  };
}

/** Both the picker and its launch gate consume the same held credential overlay. */
function Recovery({ load, listing }: {
  load: () => Promise<AgentRosterEntry>;
  listing: () => Promise<CredentialModelListing>;
}) {
  const [raw, setRaw] = useState(new Map([["goose", accountRow("goose")]]));
  const [targets, setTargets] = useState<readonly RunTargetSelection[]>([{
    harness: "goose", gateway: "litellm", providerModelId: "vendor/free", credentialId: CREDENTIAL_ID, credentialSource: "byo_api_key",
  }]);
  const [listings, setListings] = useState<ReadonlyMap<string, CredentialModelListing>>(new Map());
  const rows = rosterWithListings([...raw.values()], listings);
  return <>
    <output data-testid="held">{listings.get(CREDENTIAL_ID)?.freshness === "unavailable" ? "held" : "clear"}</output>
    <output data-testid="gate">{credentialListingRefusal(rows, targets, listings) ?? "ready"}</output>
    <AgentSelector
      agents={[accountRow("goose"), accountRow("aider")].map(verdictOf)}
      rows={new Map(rows.map((row) => [row.name, row]))}
      targets={targets}
      onTargetsChange={setTargets}
      maxTargets={1}
      devUserId="live-recovery-viewer"
      loadCredentialModels={listing}
      onCredentialListingsChange={setListings}
      onLoadAgentModels={async () => {
        const row = await load();
        setRaw((current) => new Map(current).set(row.name, row));
        return row;
      }}
    />

  </>;
}

const failure = { items: [], total: 0, freshness: "unavailable" as const, reason: "provider_unavailable" as const };
/** A model whose price deadline remains near the test's fake clock. */
function liveModel(id: string) {
  const item = model(id);
  return { ...item, price: { ...item.price, observedAt: "1970-01-01T00:00:00.000Z" } };
}
afterEach(() => vi.restoreAllMocks());

describe("live credential roster recovery", () => {
  it("loads the complete account list once after the live roster recovers", async () => {
    let now = 1000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    const listing = vi.fn()
      .mockResolvedValueOnce({ ...failure, liveAccountCatalog: true })
      .mockResolvedValue({ items: [{ ...liveModel("vendor/beyond-page"), provider: "cheaperinference", displayName: "Beyond Page" }], total: 1, freshness: "fresh", liveAccountCatalog: true });
    render(<Recovery load={async () => accountRow("aider")} listing={listing} />);
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("held"));
    now = 2000;
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await waitFor(() => expect(listing).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByText("Beyond Page")).toBeInTheDocument());
  });

  it("does not offer stored-list refresh for a live account failure", async () => {
    render(<Recovery load={async () => accountRow("aider")} listing={async () => ({ ...failure, liveAccountCatalog: true })} />);
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("held"));
    expect(screen.queryByRole("link", { name: "Refresh models in Settings" })).not.toBeInTheDocument();
  });

  it("keeps stored-list refresh for a stored account failure", async () => {
    render(<Recovery load={async () => accountRow("aider")} listing={async () => ({ ...failure, liveAccountCatalog: false })} />);
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("held"));
    expect(screen.getByRole("link", { name: "Refresh models in Settings" })).toBeInTheDocument();
  });

  it("retries a live account when run setup is reopened", async () => {
    const listing = vi.fn()
      .mockResolvedValueOnce({ ...failure, liveAccountCatalog: true })
      .mockResolvedValue({ items: [liveModel("vendor/free")], total: 1, freshness: "fresh", liveAccountCatalog: true });
    const view = render(<Recovery load={async () => accountRow("aider")} listing={listing} />);
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("held"));
    view.unmount();
    render(<Recovery load={async () => accountRow("aider")} listing={listing} />);
    await waitFor(() => expect(listing).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByTestId("gate")).toHaveTextContent("ready"));
  });

  it.each([true, false, undefined])("a later success clears only a known live hold (%s)", async (liveAccountCatalog) => {
    let now = 1000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    const listing = vi.fn()
      .mockResolvedValueOnce({ ...failure, liveAccountCatalog })
      .mockResolvedValue({ items: [liveModel("vendor/free")], total: 1, freshness: "fresh", liveAccountCatalog });
    const load = vi.fn(async () => accountRow("aider"));
    render(<Recovery load={load} listing={listing} />);
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("held"));
    now = 2000;
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent(liveAccountCatalog ? "clear" : "held"));
    expect(screen.getByTestId("gate").textContent === "ready").toBe(liveAccountCatalog === true);
    expect(listing).toHaveBeenCalledTimes(liveAccountCatalog ? 2 : 1);
  });

  it("keeps the known earlier-issued/later-settled limitation explicit", async () => {
    let now = 1000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    let answerRoster!: (row: AgentRosterEntry) => void;
    let answerListing!: (value: CredentialModelListing) => void;
    const listing = vi.fn(() => new Promise<CredentialModelListing>((resolve) => { answerListing = resolve; }));
    const load = vi.fn(() => new Promise<AgentRosterEntry>((resolve) => { answerRoster = resolve; }));
    render(<Recovery load={load} listing={listing} />);
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    now = 2000;
    await act(async () => answerListing({ ...failure, liveAccountCatalog: true }));
    expect(screen.getByTestId("held")).toHaveTextContent("held");
    now = 3000;
    await act(async () => answerRoster(accountRow("aider")));
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("clear"));
    expect(screen.getByTestId("gate")).toHaveTextContent("ready");
  });

  it.each(["same settlement", "different credential", "unavailable roster"])("keeps the hold for %s", async (condition) => {
    let now = 1000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    const row = accountRow("aider", condition === "different credential" ? OTHER_CREDENTIAL_ID : CREDENTIAL_ID);
    const read = condition === "unavailable roster" ? {
      ...row, modelRoutes: row.modelRoutes?.map((route) => ({ ...route, catalog: { ...route.catalog, freshness: "unavailable" as const, choices: [] } })),
    } : row;
    const listing = vi.fn(async () => ({ ...failure, liveAccountCatalog: true }));
    render(<Recovery load={async () => read} listing={listing} />);
    await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("held"));
    if (condition !== "same settlement") now = 2000;
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    expect(screen.getByTestId("held")).toHaveTextContent("held");
    expect(listing).toHaveBeenCalledTimes(condition === "different credential" ? 2 : 1);
  });

  it("reads once after recovery and again only after a listing event", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      installFakeEventSource();
      const { Wrapper } = liveWrapper();
      const listing = vi.fn()
        .mockResolvedValueOnce({ ...failure, liveAccountCatalog: true })
        .mockResolvedValueOnce({ items: [liveModel("vendor/free")], total: 1, freshness: "fresh", liveAccountCatalog: true })
        .mockResolvedValue({ ...failure, liveAccountCatalog: true });
      render(<Wrapper><Recovery load={async () => accountRow("aider")} listing={listing} /></Wrapper>);
      await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("held"));
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
      await waitFor(() => expect(screen.getByTestId("held")).toHaveTextContent("clear"));
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(listing).toHaveBeenCalledTimes(2);
      await act(async () => { emitChange(streamSubjects()); await vi.advanceTimersByTimeAsync(1); });
      await waitFor(() => expect(listing).toHaveBeenCalledTimes(3));
      expect(screen.getByTestId("held")).toHaveTextContent("held");
    } finally {
      vi.useRealTimers();
    }
  });
});
