import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentModelRoute, AgentRosterEntry, Credential, RunTargetSelection } from "@/contracts";
import * as client from "@/data/client";
import { verdictOf } from "@/data/roster.test-support";
import {
  emitChange,
  installFakeEventSource,
  liveWrapper,
  streamSubjects,
} from "@/lib/live-events.test-support";

import { AgentSelector } from "./agent-selector";
import {
  CREDENTIAL_ID,
  OTHER_CREDENTIAL_ID,
  model,
  nativeRouteFixtures,
  openRouterAgent,
  selectorRoster,
} from "./agent-selector.test-support";

// The roster lists a sign-in's or own key's models only when a read names it (#1784).

describe("AgentSelector own-key route picks", () => {
  /** An own key's route as the API sends it; a key the read did not list has no `freshness`. */
  const ownKey = (credentialId: string, label: string, choices: string[]) => ({
    provider: "cheaperinference" as const,
    credentialId,
    credentialLabel: label,
    gateway: "litellm" as const,
    catalog: {
      state: "gateway_proven" as const,
      choices,
      ...(choices.length ? { freshness: "fresh" as const } : {}),
    },
  });
  /** Goose's row offering exactly `routes`. */
  const gooseRow = (routes: readonly AgentModelRoute[]): AgentRosterEntry => ({
    ...openRouterAgent("goose", []),
    credentialProvider: undefined,
    satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined,
    modelCatalog: { state: "gateway_proven", choices: [], models: [] },
    modelRoutes: routes,
  });
  const listedModel = "cheaperinference/acme-model";
  /** A goose card on the default own key. */
  const gooseCard: RunTargetSelection = {
    harness: "goose",
    providerModelId: listedModel,
    gateway: "litellm",
    credentialId: CREDENTIAL_ID,
    credentialSource: "byo_api_key",
  };

  it.each([["claude-code", "codex"], ["codex", "claude-code"]])(
    "keeps the saved gateway key when replacing %s with %s",
    async (from, to) => {
      const row = (name: string, named?: string): AgentRosterEntry => ({
        ...gooseRow([
          ownKey(CREDENTIAL_ID, "Default CI", ["cheaperinference/default"]),
          ownKey(OTHER_CREDENTIAL_ID, "Personal CI", named === OTHER_CREDENTIAL_ID ? [listedModel] : []),
        ]),
        name,
      });
      const previous = row(from, OTHER_CREDENTIAL_ID);
      const onChange = vi.fn();
      const load = vi.fn(async (name: string, key?: string) => row(name, key));
      render(<AgentSelector
        agents={[previous, row(to)].map(verdictOf)}
        rows={new Map([[from, previous]])}
        targets={[{ ...gooseCard, harness: from, credentialId: OTHER_CREDENTIAL_ID }]}
        onTargetsChange={onChange}
        onLoadAgentModels={load}
        maxTargets={1}
      />);

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), to);

      await waitFor(() => expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ harness: to, gateway: "litellm", credentialId: OTHER_CREDENTIAL_ID, providerModelId: listedModel }),
      ], [0]));
      expect(load).toHaveBeenCalledWith(to, OTHER_CREDENTIAL_ID);
    },
  );

  it("keeps a failed non-default key visible with its reason", async () => {
    const row = gooseRow([
      ownKey(CREDENTIAL_ID, "Default CI", [listedModel]),
      ownKey(OTHER_CREDENTIAL_ID, "Personal CI", []),
    ]);
    const load = vi.fn(async (id: string) => id === OTHER_CREDENTIAL_ID
      ? { items: [], total: 0, freshness: "unavailable" as const, reason: "provider_timeout" as const }
      : { items: [], total: 0, freshness: "fresh" as const });
    render(<AgentSelector {...selectorRoster([row])} targets={[gooseCard]} onTargetsChange={vi.fn()} loadCredentialModels={load} />);
    const route = screen.getByRole("combobox", { name: "goose route" });
    await waitFor(() => expect(load).toHaveBeenCalledWith(OTHER_CREDENTIAL_ID, expect.any(AbortSignal)));
    const option = await within(route).findByRole("option", { name: /Personal CI.*timed out/i });
    expect(option).toBeDisabled();
  });

  it("moves a card onto an unlisted own key only after reading its row naming that key (#1784)", async () => {
    const otherModel = "cheaperinference/other-model";
    /** Goose's row with the default key listed and the other key carrying `other`. */
    const routed = (other: string[]): AgentRosterEntry => ({
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], models: [] },
      modelRoutes: [
        ownKey(CREDENTIAL_ID, "Default CI", [listedModel]),
        // The read named no other key, so its route carries no list.
        ownKey(OTHER_CREDENTIAL_ID, "Personal CI", other),
      ],
    });
    const waiting: Array<() => void> = [];
    const load = vi.fn(
      () => new Promise<AgentRosterEntry>((settle) => waiting.push(() => settle(routed([otherModel])))),
    );
    const onChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([routed([])])}
        onLoadAgentModels={load}
        // A card with no model takes the read row's default, which shows the read was used (T14b).
        targets={[
          {
            harness: "goose",
            gateway: "litellm",
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
        ]}
        onTargetsChange={onChange}
        // No key's own listing arrives, so only the row read can list the key.
        loadCredentialModels={() => new Promise(() => undefined)}
      />,
    );
    const route = screen.getByRole("combobox", { name: "goose route" });
    expect(within(route).getByRole("option", { name: /Personal CI$/ })).toBeEnabled();

    await userEvent.selectOptions(route, `byok:${OTHER_CREDENTIAL_ID}`);

    expect(load).toHaveBeenCalledWith("goose", OTHER_CREDENTIAL_ID, undefined);
    expect(onChange).not.toHaveBeenCalled();
    expect(route).toBeDisabled();
    await act(async () => waiting.splice(0).forEach((answer) => answer()));
    await waitFor(() => expect(route).toBeEnabled());
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        harness: "goose",
        providerModelId: otherModel,
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      }),
    ], [0]);
  });

  it.each([
    ["lists no model", "goose: no model available"],
    ["fails", "roster read failed"],
  ])("keeps the card and refuses an own key whose row read %s, with removal off meanwhile (#1784)", async (outcome, refusal) => {
    const listedKey = ownKey(CREDENTIAL_ID, "Default CI", [listedModel]);
    const waiting: Array<() => void> = [];
    // The named read drops the key's route when its listing came back with no model.
    const load = vi.fn(
      () =>
        new Promise<AgentRosterEntry>((settle, fail) =>
          waiting.push(() =>
            outcome === "fails"
              ? fail(new Error("roster read failed"))
              : settle(gooseRow([listedKey])),
          ),
        ),
    );
    const onChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([gooseRow([listedKey, ownKey(OTHER_CREDENTIAL_ID, "Personal CI", [])])])}
        onLoadAgentModels={load}
        targets={[
          {
            harness: "goose",
            providerModelId: listedModel,
            gateway: "litellm",
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
        ]}
        onTargetsChange={onChange}
        loadCredentialModels={() => new Promise(() => undefined)}
      />,
    );
    const route = screen.getByRole("combobox", { name: "goose route" });

    await userEvent.selectOptions(route, `byok:${OTHER_CREDENTIAL_ID}`);

    // A removal during the read would shift the card the pick applies to.
    expect(screen.getByRole("button", { name: "Remove goose target" })).toBeDisabled();
    await act(async () => waiting.splice(0).forEach((answer) => answer()));
    await waitFor(() => expect(route).toBeEnabled());
    expect(screen.getByRole("button", { name: "Remove goose target" })).toBeEnabled();
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText(refusal)).toBeInTheDocument();
  });

  it("leaves a key stored stale and empty pickable, and keeps the card when the read answers the same (STA-872)", async () => {
    const listedKey = ownKey(CREDENTIAL_ID, "Default CI", [listedModel]);
    const spare = ownKey(OTHER_CREDENTIAL_ID, "Personal CI", []);
    const row = gooseRow([listedKey, { ...spare, catalog: { ...spare.catalog, freshness: "stale" as const, reason: "cache_expired" as const } }]);
    const onChange = vi.fn();
    render(
      <AgentSelector {...selectorRoster([row])} onLoadAgentModels={async () => row} targets={[gooseCard]} onTargetsChange={onChange} loadCredentialModels={() => new Promise(() => undefined)} />,
    );
    const route = screen.getByRole("combobox", { name: "goose route" });
    expect(within(route).getByRole("option", { name: /Personal CI$/ })).toBeEnabled();

    await userEvent.selectOptions(route, `byok:${OTHER_CREDENTIAL_ID}`);

    expect(await screen.findByText("goose: The model list could not be read.")).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("shows an own key's refusal on a locked join, which has no harness picker (#1784 review)", async () => {
    const listedKey = ownKey(CREDENTIAL_ID, "Default CI", [listedModel]);
    const onChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([gooseRow([listedKey, ownKey(OTHER_CREDENTIAL_ID, "Personal CI", [])])])}
        onLoadAgentModels={vi.fn(() => Promise.reject(new Error("roster read failed")))}
        targets={[gooseCard]}
        onTargetsChange={onChange}
        loadCredentialModels={() => new Promise(() => undefined)}
        targetLocked
      />,
    );
    expect(screen.queryByRole("combobox", { name: "Harness" })).toBeNull();

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "goose route" }),
      `byok:${OTHER_CREDENTIAL_ID}`,
    );

    expect(await screen.findByText("roster read failed")).toHaveAttribute("role", "alert");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("moves a card onto an own key when its release changes during the read (#1784 review)", async () => {
    const user = userEvent.setup();
    const otherModel = "cheaperinference/other-model";
    const olderModel = "cheaperinference/older-model";
    /** Goose's versioned row, with the other key carrying `other`. */
    const versionedRow = (other: string[]): AgentRosterEntry => ({
      ...gooseRow([
        ownKey(CREDENTIAL_ID, "Default CI", [listedModel]),
        ownKey(OTHER_CREDENTIAL_ID, "Personal CI", other),
      ]),
      harnessVersions: {
        versions: ["1.4.0", "1.3.0"],
        newestVersion: "1.4.0",
        syncedAt: "2026-09-23T20:00:00Z",
      },
    });
    const waiting: Array<() => void> = [];
    // Each release lists a different model on the other key, so the card shows which read it took.
    const load = vi.fn(
      (_name: string, _credentialId?: string, version?: string) =>
        new Promise<AgentRosterEntry>((settle) =>
          waiting.push(() => settle(versionedRow([version === "1.3.0" ? olderModel : otherModel])))),
    );
    const release = () => act(async () => waiting.splice(0).forEach((answer) => answer()));
    const onChange = vi.fn();
    // No model, so the model the card takes shows which release's read it used (T14b).
    const onNewest: RunTargetSelection = {
      harness: "goose",
      gateway: "litellm",
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
      harnessVersion: "1.4.0",
    };
    /** The selector holding its own cards, so a release pick lands before the read answers. */
    function Picking() {
      const [targets, setTargets] = useState<readonly RunTargetSelection[]>([onNewest]);
      return (
        <AgentSelector
          {...selectorRoster([versionedRow([])], [onNewest, { ...onNewest, harnessVersion: "1.3.0" }])}
          onLoadAgentModels={load}
          targets={targets}
          onTargetsChange={(next) => {
            onChange(next);
            setTargets(next);
          }}
          loadCredentialModels={() => new Promise(() => undefined)}
          pickHarnessVersions
        />
      );
    }
    render(<Picking />);

    await user.selectOptions(
      screen.getByRole("combobox", { name: "goose route" }),
      `byok:${OTHER_CREDENTIAL_ID}`,
    );
    const picker = screen.getByRole("combobox", { name: "goose version" });
    await user.clear(picker);
    await user.type(picker, "1.3.0");
    await user.tab();
    await release();
    // The card is on a new release, so the pick reads that release's row naming the key.
    await waitFor(() => expect(load).toHaveBeenCalledWith("goose", OTHER_CREDENTIAL_ID, "1.3.0"));
    await release();

    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({
          credentialId: OTHER_CREDENTIAL_ID,
          providerModelId: olderModel,
          harnessVersion: "1.3.0",
        }),
      ]),
    );
  });

  const otherModel = "cheaperinference/other-model";
  /** Goose's row with both keys listed, as a plugin card holds them. */
  const twoKeyRow = () =>
    gooseRow([
      ownKey(CREDENTIAL_ID, "Default CI", [listedModel]),
      ownKey(OTHER_CREDENTIAL_ID, "Personal CI", [otherModel]),
    ]);
  /** A saved plugin pick as the page reopens it: its key named, with no credential source. */
  const savedPick: RunTargetSelection = {
    harness: "goose",
    providerModelId: listedModel,
    gateway: "litellm",
    credentialId: CREDENTIAL_ID,
  };
  /** A fake listing transport answering an empty fresh list. */
  const freshListing = async () => ({ items: [], total: 0, freshness: "fresh" as const });
  /** The key ids a fake listing transport was asked for, in order. */
  const asked = (load: { mock: { calls: unknown[][] } }) => load.mock.calls.map(([id]) => id);

  it("lists only the selected key when plugin picks read on demand", async () => {
    const load = vi.fn(freshListing);
    render(<AgentSelector {...selectorRoster([twoKeyRow()])} targets={[savedPick]} onTargetsChange={vi.fn()} loadCredentialModels={load} onDemandReads />);
    await waitFor(() => expect(load).toHaveBeenCalledWith(CREDENTIAL_ID, expect.any(AbortSignal)));
    await act(async () => {});

    expect(asked(load)).toEqual([CREDENTIAL_ID]);
  });

  it("lists the other key instead when that is the selected one", async () => {
    const load = vi.fn(freshListing);
    const onOther: RunTargetSelection = { ...savedPick, providerModelId: otherModel, credentialId: OTHER_CREDENTIAL_ID };
    render(<AgentSelector {...selectorRoster([twoKeyRow()])} targets={[onOther]} onTargetsChange={vi.fn()} loadCredentialModels={load} onDemandReads />);
    await waitFor(() => expect(load).toHaveBeenCalledWith(OTHER_CREDENTIAL_ID, expect.any(AbortSignal)));
    await act(async () => {});

    expect(asked(load)).toEqual([OTHER_CREDENTIAL_ID]);
  });

  it("still lists every own key for a launch, which judges each key's live verdict", async () => {
    const load = vi.fn(freshListing);
    render(<AgentSelector {...selectorRoster([twoKeyRow()])} targets={[gooseCard]} onTargetsChange={vi.fn()} loadCredentialModels={load} />);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));

    expect(asked(load).sort()).toEqual([CREDENTIAL_ID, OTHER_CREDENTIAL_ID].sort());
  });

  it("lists a key once the viewer switches the card onto its route", async () => {
    const user = userEvent.setup();
    const load = vi.fn(freshListing);
    const row = twoKeyRow();
    /** The selector holding its own card, as the plugin page does. */
    function Switching() {
      const [targets, setTargets] = useState<readonly RunTargetSelection[]>([savedPick]);
      return (
        <AgentSelector
          {...selectorRoster([row])}
          onLoadAgentModels={async () => row}
          targets={targets}
          onTargetsChange={setTargets}
          loadCredentialModels={load}
          onDemandReads
        />
      );
    }
    render(<Switching />);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));

    await user.selectOptions(screen.getByRole("combobox", { name: "goose route" }), `byok:${OTHER_CREDENTIAL_ID}`);

    await waitFor(() => expect(asked(load)).toEqual([CREDENTIAL_ID, OTHER_CREDENTIAL_ID]));
  });

  it("shows an unselected key's stored refusal with no listing read for it", async () => {
    const revoked: AgentModelRoute = {
      ...ownKey(OTHER_CREDENTIAL_ID, "Personal CI", []),
      catalog: { state: "gateway_proven" as const, choices: [], freshness: "unavailable" as const, reason: "credential_unusable" as const },
    };
    const load = vi.fn(freshListing);
    render(<AgentSelector {...selectorRoster([gooseRow([ownKey(CREDENTIAL_ID, "Default CI", [listedModel]), revoked])])} targets={[savedPick]} onTargetsChange={vi.fn()} loadCredentialModels={load} onDemandReads />);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
    await act(async () => {});

    expect(within(screen.getByRole("combobox", { name: "goose route" })).getByRole("option", { name: /Personal CI/ })).toBeDisabled();
    expect(asked(load)).toEqual([CREDENTIAL_ID]);
  });
  /** The default key's list as its plugin card carries it whole (STA-872). */
  const stored = new Map([[CREDENTIAL_ID, { items: [model(listedModel)], total: 1, freshness: "fresh" as const }]]);
  const unavailable = { items: [], total: 0, freshness: "unavailable" as const, reason: "provider_unavailable" as const };

  it("reads no key its card lists whole, and stops a read in flight when the card comes (STA-872)", async () => {
    const signals: AbortSignal[] = [];
    const answers: Array<(listing: typeof unavailable) => void> = [];
    const load = vi.fn((_id: string, signal?: AbortSignal) => {
      if (signal) signals.push(signal);
      return new Promise<typeof unavailable>((resolve) => answers.push(resolve));
    });
    const published = vi.fn();
    const props = { ...selectorRoster([twoKeyRow()]), targets: [savedPick], onTargetsChange: vi.fn(), loadCredentialModels: load, onCredentialListingsChange: published, onDemandReads: true };
    const view = render(<AgentSelector {...props} />);
    expect(load).toHaveBeenCalledTimes(1);

    view.rerender(<AgentSelector {...props} storedListings={stored} />);
    expect(signals[0].aborted).toBe(true);
    await act(async () => answers[0](unavailable));

    expect(published.mock.lastCall?.[0].has(CREDENTIAL_ID)).toBe(false);
    expect(asked(load)).toEqual([CREDENTIAL_ID]);
    const fresh = vi.fn(freshListing);
    render(<AgentSelector {...props} loadCredentialModels={fresh} storedListings={stored} />);
    await act(async () => {});
    expect(fresh).not.toHaveBeenCalled();
  });

  it("drops a held listing for a card that lists its key whole, and reads again once one stops (STA-872)", async () => {
    const load = vi.fn(async () => unavailable);
    const published = vi.fn();
    const props = { ...selectorRoster([twoKeyRow()]), targets: [savedPick], onTargetsChange: vi.fn(), loadCredentialModels: load, onCredentialListingsChange: published, onDemandReads: true };
    const view = render(<AgentSelector {...props} />);
    await act(async () => { await load.mock.results[0]?.value; });
    expect(published.mock.lastCall?.[0].get(CREDENTIAL_ID)).toEqual(unavailable);

    view.rerender(<AgentSelector {...props} storedListings={stored} />);
    expect(published.mock.lastCall?.[0].has(CREDENTIAL_ID)).toBe(false);
    expect(within(screen.getByRole("combobox", { name: "goose route" })).getByRole("option", { name: /Default CI/ })).toBeEnabled();

    view.rerender(<AgentSelector {...props} />);
    expect(load).toHaveBeenCalledTimes(2);
  });
});

describe("AgentSelector OpenRouter search on demand", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });
  const pick: RunTargetSelection = {
    harness: "aider",
    providerModelId: "acme/one",
    credentialId: CREDENTIAL_ID,
    credentialSource: "byo_api_key",
  };
  /** The search transport, answering one empty page. */
  const stubSearch = () =>
    vi.spyOn(client, "fetchOpenRouterModelSearch").mockResolvedValue({ items: [], total: 0, limit: 20, offset: 0, providerTotal: 0 });
  /** Mounts the aider card, reading on demand or not. */
  const renderPick = (onDemandReads: boolean) =>
    render(
      <AgentSelector
        {...selectorRoster([openRouterAgent("aider", [model("acme/one")])])}
        targets={[pick]}
        onTargetsChange={vi.fn()}
        devUserId="dev-user"
        loadCredentialModels={async () => ({ items: [], total: 0, freshness: "fresh" as const })}
        onDemandReads={onDemandReads}
      />,
    );

  it("sends no catalog search until the viewer types", async () => {
    vi.useFakeTimers();
    const search = stubSearch();
    renderPick(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(search).not.toHaveBeenCalled();

    fireEvent.change(screen.getByRole("combobox", { name: "aider model" }), { target: { value: "gp" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });

    expect(search).toHaveBeenCalledTimes(1);
    expect(search).toHaveBeenCalledWith({ q: "gp", freeOnly: false, limit: 20, offset: 0 }, expect.anything());
  });

  it("still searches on open for a launch", async () => {
    vi.useFakeTimers();
    const search = stubSearch();
    renderPick(false);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });

    expect(search).toHaveBeenCalledTimes(1);
    expect(search).toHaveBeenCalledWith({ q: undefined, freeOnly: false, limit: 20, offset: 0 }, expect.anything());
  });
});

describe("AgentSelector sign-in switches", () => {
  const { claude, credential, target, two, route } = nativeRouteFixtures();

  it("reads a sign-in's model list before moving the card to it (#1784)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    /** One sign-in's choice on the row, listing `choices`. */
    const choice = (id: string, label: string, choices: string[]) => ({
      credentialId: id,
      kind: "oauth_subscription" as const,
      source: "byo_oauth" as const,
      label,
      preferred: id === CREDENTIAL_ID,
      modelCatalog: { state: "credential_derived" as const, choices },
    });
    // As the API answers: only the preferred and the named sign-in's lists are read.
    const unnamed: AgentRosterEntry = {
      ...claude,
      credentialChoices: [
        choice(CREDENTIAL_ID, "Anthropic 2", ["claude-sonnet-5", "claude-opus-5"]),
        choice(OTHER_CREDENTIAL_ID, "Main", []),
      ],
    };
    const named: AgentRosterEntry = {
      ...unnamed,
      credentialChoices: [
        choice(CREDENTIAL_ID, "Anthropic 2", ["claude-sonnet-5", "claude-opus-5"]),
        choice(OTHER_CREDENTIAL_ID, "Main", ["claude-haiku-5"]),
      ],
    };
    const load = vi.fn(async (_name: string, credentialId?: string) =>
      credentialId === OTHER_CREDENTIAL_ID ? named : unnamed);
    /** The selector keeping the targets it hands back. */
    function Picked() {
      const [targets, setTargets] = useState<readonly RunTargetSelection[]>([target]);
      return (
        <AgentSelector
          {...selectorRoster([unnamed])}
          onLoadAgentModels={load}
          targets={targets}
          onTargetsChange={(next) => {
            onChange(next);
            setTargets(next);
          }}
          credentials={two}
        />
      );
    }
    render(<Picked />);

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);

    expect(load).toHaveBeenCalledWith("claude-code", OTHER_CREDENTIAL_ID, undefined);
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({
          credentialId: OTHER_CREDENTIAL_ID,
          providerModelId: "claude-haiku-5",
        }),
      ]),
    );
  });

  /** `agent`'s row as a read naming `Main` returns it: `Main` lists `other`. */
  const namedRow = (agent: AgentRosterEntry, other: string[]): AgentRosterEntry => ({
    ...agent,
    credentialChoices: [
      {
        credentialId: CREDENTIAL_ID, kind: "oauth_subscription", source: "byo_oauth",
        label: "Anthropic 2", preferred: true, modelCatalog: agent.modelCatalog,
      },
      {
        credentialId: OTHER_CREDENTIAL_ID, kind: "oauth_subscription", source: "byo_oauth",
        label: "Main", preferred: false,
        modelCatalog: { state: "credential_derived", choices: other },
      },
    ],
  });

  /** Reads naming `Main` wait until `release` answers each with its agent's row. */
  function deferredMainReads(agents: readonly AgentRosterEntry[]) {
    const waiting: Array<() => void> = [];
    const load = vi.fn((name: string, credentialId?: string) => {
      const agent = agents.find((candidate) => candidate.name === name)!;
      if (credentialId !== OTHER_CREDENTIAL_ID) return Promise.resolve(namedRow(agent, []));
      return new Promise<AgentRosterEntry>((settle) => {
        waiting.push(() => settle(namedRow(agent, ["claude-haiku-5", "claude-sonnet-4"])));
      });
    });
    const release = () => act(async () => waiting.splice(0).forEach((answer) => answer()));
    return { load, release };
  }

  /** The selector over `agents` (held as `rows`) whose credential reads go through `load`. */
  function Switching({
    agents,
    rows = agents.map((agent) => namedRow(agent, [])),
    credentials = two,
    initial,
    load,
    onChange,
    pickHarnessVersions = false,
  }: {
    agents: readonly AgentRosterEntry[];
    rows?: readonly AgentRosterEntry[];
    credentials?: readonly Credential[];
    initial: readonly RunTargetSelection[];
    load: (name: string, credentialId?: string) => Promise<AgentRosterEntry>;
    onChange: (targets: readonly RunTargetSelection[]) => void;
    pickHarnessVersions?: boolean;
  }) {
    const [targets, setTargets] = useState(initial);
    return (
      <AgentSelector
        {...selectorRoster(rows, initial)}
        onLoadAgentModels={load}
        targets={targets}
        onTargetsChange={(next) => {
          onChange(next);
          setTargets(next);
        }}
        credentials={credentials}
        pickHarnessVersions={pickHarnessVersions}
      />
    );
  }

  it("shows a switch's refusal on a locked join, which has no harness picker (#1784 review)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const load = vi.fn((_name: string, credentialId?: string) =>
      credentialId === OTHER_CREDENTIAL_ID
        ? Promise.reject(new Error("roster read failed"))
        : Promise.resolve(namedRow(claude, [])));
    render(
      <AgentSelector
        {...selectorRoster([namedRow(claude, [])])}
        onLoadAgentModels={load}
        targets={[target]}
        onTargetsChange={onChange}
        credentials={two}
        targetLocked
      />,
    );
    expect(screen.queryByRole("combobox", { name: "Harness" })).toBeNull();

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);

    expect(await screen.findByText("roster read failed")).toHaveAttribute("role", "alert");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("keeps a release picked while a switch reads (#1784 review)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const versioned: AgentRosterEntry = {
      ...claude,
      harnessVersions: {
        versions: ["2.1.280", "2.1.279", "2.1.270"],
        newestVersion: "2.1.280",
        syncedAt: "2026-09-23T20:00:00Z",
      },
    };
    const { load, release } = deferredMainReads([versioned]);
    render(
      <Switching
        agents={[versioned]}
        initial={[{ ...target, harnessVersion: "2.1.279" }]}
        load={load}
        onChange={onChange}
        pickHarnessVersions
      />,
    );

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    const picker = screen.getByRole("combobox", { name: "claude-code version" });
    await user.clear(picker);
    await user.type(picker, "2.1.270");
    await user.tab();
    await release();
    // The card is on a new release, so the switch reads that release's row too.
    await waitFor(() =>
      expect(load).toHaveBeenCalledWith("claude-code", OTHER_CREDENTIAL_ID, "2.1.270"));
    await release();

    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ credentialId: OTHER_CREDENTIAL_ID, harnessVersion: "2.1.270" }),
      ]),
    );
  });

  it("moves a card to another sign-in only after reading its row, onto that list's first model (#1784)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const { load, release } = deferredMainReads([claude]);
    render(<Switching agents={[claude]} initial={[target]} load={load} onChange={onChange} />);

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);

    expect(load).toHaveBeenCalledWith("claude-code", OTHER_CREDENTIAL_ID, undefined);
    expect(onChange).not.toHaveBeenCalled();
    expect(route()).toBeDisabled();
    expect(route()).toHaveValue(CREDENTIAL_ID);

    await release();

    await waitFor(() => expect(route()).toBeEnabled());
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ credentialId: OTHER_CREDENTIAL_ID, providerModelId: "claude-haiku-5" }),
    ]);
    // No card ever pairs the new sign-in with a model from the old sign-in's list.
    const moved = (onChange.mock.calls as [readonly RunTargetSelection[]][])
      .flatMap(([next]) => next)
      .filter((item) => item.credentialId === OTHER_CREDENTIAL_ID);
    expect(moved.map((item) => item.providerModelId)).not.toContain("claude-sonnet-5");
    expect(moved.map((item) => item.providerModelId)).not.toContain("claude-opus-5");
  });

  it("still moves the cards when a model changes during the read (#1784 review)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const { load, release } = deferredMainReads([claude]);
    render(<Switching agents={[claude]} initial={[target]} load={load} onChange={onChange} />);

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    await user.selectOptions(
      screen.getByRole("combobox", { name: "claude-code model" }),
      "claude-opus-5",
    );
    await release();

    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ credentialId: OTHER_CREDENTIAL_ID, providerModelId: "claude-haiku-5" }),
      ]),
    );
  });

  it("disables every card's route select while a switch reads (#1784 review)", async () => {
    const user = userEvent.setup();
    const sibling: AgentRosterEntry = { ...claude, name: "claude-cli-2" };
    const { load, release } = deferredMainReads([claude, sibling]);
    render(
      <Switching
        agents={[claude, sibling]}
        initial={[target, { ...target, harness: "claude-cli-2" }]}
        load={load}
        onChange={vi.fn()}
      />,
    );

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);

    expect(route()).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "claude-cli-2 route" })).toBeDisabled();
    await release();
    await waitFor(() => expect(route()).toBeEnabled());
  });

  it("reads and moves a card added while a switch reads (#1784 review)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const sibling: AgentRosterEntry = { ...claude, name: "claude-cli-2" };
    const { load, release } = deferredMainReads([claude, sibling]);
    render(<Switching agents={[claude, sibling]} initial={[target]} load={load} onChange={onChange} />);

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-cli-2");
    await release();
    await waitFor(() =>
      expect(load).toHaveBeenCalledWith("claude-cli-2", OTHER_CREDENTIAL_ID, undefined));
    await release();

    // An unordered native pick replaces the card, and the switch reads and moves the new one.
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({
          harness: "claude-cli-2", credentialId: OTHER_CREDENTIAL_ID, providerModelId: "claude-haiku-5",
        }),
      ]),
    );
  });

  it("moves no card when one added during the reads cannot use the sign-in (#1784 review)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const keyChoice = {
      credentialId: CREDENTIAL_ID, kind: "api_key" as const, source: "byo_api_key" as const,
      label: "Key", preferred: true, modelCatalog: claude.modelCatalog,
    };
    const keyed: AgentRosterEntry = {
      ...claude,
      satisfyingCredentialSource: "byo_api_key",
      credentialChoices: [
        keyChoice,
        {
          credentialId: OTHER_CREDENTIAL_ID, kind: "oauth_subscription", source: "byo_oauth",
          label: "Main", preferred: false,
          modelCatalog: { state: "credential_derived", choices: ["claude-haiku-5"] },
        },
      ],
    };
    // A harness taking only API keys cannot run on the `Main` subscription.
    const keyOnly: AgentRosterEntry = {
      ...claude,
      name: "claude-cli-2",
      credentialKinds: ["api_key"],
      satisfyingCredentialSource: "byo_api_key",
      credentialChoices: [keyChoice],
    };
    const waiting: Array<() => void> = [];
    const load = vi.fn((name: string, credentialId?: string) =>
      name === "claude-code" && credentialId === OTHER_CREDENTIAL_ID
        ? new Promise<AgentRosterEntry>((settle) => waiting.push(() => settle(keyed)))
        : Promise.resolve(name === "claude-code" ? keyed : keyOnly));
    render(
      <Switching
        agents={[claude, keyOnly]}
        rows={[keyed, keyOnly]}
        credentials={[
          credential(CREDENTIAL_ID, "Key", {
            kind: "api_key", credentialSource: "byo_api_key", isDefault: true,
          }),
          credential(OTHER_CREDENTIAL_ID, "Main"),
        ]}
        initial={[{ ...target, credentialSource: "byo_api_key" }]}
        load={load}
        onChange={onChange}
      />,
    );

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-cli-2");
    await act(async () => waiting.splice(0).forEach((answer) => answer()));

    // The new pick replaced the card, so the refusal leaves it on the key it was added on.
    expect(await screen.findByText("cannot run claude-cli-2")).toBeInTheDocument();
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ harness: "claude-cli-2", credentialId: CREDENTIAL_ID }),
    ]);
  });

  it("keeps every card and shows the refusal when a switch's read fails (#1784 review)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const load = vi.fn((_name: string, credentialId?: string) =>
      credentialId === OTHER_CREDENTIAL_ID
        ? Promise.reject(new Error("roster read failed"))
        : Promise.resolve(namedRow(claude, [])));
    render(<Switching agents={[claude]} initial={[target]} load={load} onChange={onChange} />);

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);

    expect(await screen.findByText("roster read failed")).toBeInTheDocument();
    await waitFor(() => expect(route()).toBeEnabled());
    expect(route()).toHaveValue(CREDENTIAL_ID);
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe("AgentSelector harness picks on the run's credential", () => {
  it("refuses a harness that cannot use the run's sign-in before any read of it (#1784 review)", () => {
    const onLoadAgentModels = vi.fn(() => new Promise<AgentRosterEntry>(() => {}));
    const onTargetsChange = vi.fn();
    const goose = openRouterAgent("goose");
    const aider = openRouterAgent("aider");
    const onJoinKey: RunTargetSelection = {
      harness: "goose",
      providerModelId: goose.modelCatalog.choices[0]!,
      credentialId: "join-key",
      credentialSource: "byo_api_key",
    };
    render(
      <AgentSelector
        agents={[goose, aider].map(verdictOf)}
        rows={new Map([goose, aider].map((agent) => [agent.name, agent]))}
        targets={[onJoinKey]}
        onTargetsChange={onTargetsChange}
        onLoadAgentModels={onLoadAgentModels}
      />,
    );

    expect(
      screen.getByRole("option", { name: "aider — different satisfying credential" }),
    ).toBeDisabled();
    expect(onLoadAgentModels).not.toHaveBeenCalled();
    expect(onTargetsChange).not.toHaveBeenCalled();
  });

  const { credential } = nativeRouteFixtures();
  /** Two OpenRouter keys, the first the default. */
  const keys = [
    credential(CREDENTIAL_ID, "Default OR", {
      provider: "openrouter", kind: "api_key", credentialSource: "byo_api_key", isDefault: true,
    }),
    credential(OTHER_CREDENTIAL_ID, "Personal OR", {
      provider: "openrouter", kind: "api_key", credentialSource: "byo_api_key",
    }),
  ];
  /** `name`'s row as a read naming `named` returns it: an unnamed key's list is empty. */
  const keyedRow = (name: string, named?: string): AgentRosterEntry => {
    const base = openRouterAgent(name);
    const choice = (id: string, label: string) => ({
      credentialId: id, kind: "api_key" as const, source: "byo_api_key" as const, label,
      preferred: id === CREDENTIAL_ID,
      modelCatalog: id === CREDENTIAL_ID || id === named
        ? base.modelCatalog
        : { state: "credential_derived" as const, choices: [] },
    });
    return {
      ...base,
      credentialChoices: [choice(CREDENTIAL_ID, "Default OR"), choice(OTHER_CREDENTIAL_ID, "Personal OR")],
    };
  };
  it.each([
    ["claude-code", "codex"],
    ["codex", "claude-code"],
  ])("keeps the saved key when replacing %s with %s", async (from, to) => {
    const previous = keyedRow(from, OTHER_CREDENTIAL_ID);
    const load = vi.fn(async (name: string, key?: string) => keyedRow(name, key));
    const onChange = vi.fn();
    render(
      <AgentSelector
        agents={[previous, keyedRow(to)].map(verdictOf)}
        rows={new Map([[from, previous]])}
        targets={[{ harness: from, providerModelId: "vendor/free", credentialId: OTHER_CREDENTIAL_ID, credentialSource: "byo_api_key" }]}
        onTargetsChange={onChange}
        onLoadAgentModels={load}
        credentials={keys}
        maxTargets={1}
      />,
    );

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), to);

    await waitFor(() => expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ harness: to, credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/free" }),
    ], [0]));
    expect(load).toHaveBeenCalledWith(to, OTHER_CREDENTIAL_ID);
  });

  it("keeps an already loaded saved key when replacing a harness", async () => {
    const previous = keyedRow("claude-code", OTHER_CREDENTIAL_ID);
    const next = keyedRow("codex", OTHER_CREDENTIAL_ID);
    const onChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([previous, next])}
        targets={[{ harness: "claude-code", providerModelId: "vendor/free", credentialId: OTHER_CREDENTIAL_ID, credentialSource: "byo_api_key" }]}
        onTargetsChange={onChange}
        credentials={keys}
        maxTargets={1}
      />,
    );

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");

    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ harness: "codex", credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/free" }),
    ], [0]);
    expect(onChange.mock.lastCall?.[1]).toEqual([0]);
  });

  it("keeps the saved key on the latest replacement when reads finish out of order", async () => {
    const previous = keyedRow("claude-code", OTHER_CREDENTIAL_ID);
    const pending = new Map<string, (row: AgentRosterEntry) => void>();
    const onChange = vi.fn();
    render(<AgentSelector
      agents={[previous, keyedRow("codex"), keyedRow("goose")].map(verdictOf)}
      rows={new Map([["claude-code", previous]])}
      targets={[{ harness: "claude-code", providerModelId: "vendor/free", credentialId: OTHER_CREDENTIAL_ID, credentialSource: "byo_api_key" }]}
      onTargetsChange={onChange}
      onLoadAgentModels={(name) => new Promise((resolve) => pending.set(name, resolve))}
      credentials={keys}
      maxTargets={1}
    />);

    const picker = screen.getByRole("combobox", { name: "Harness" });
    await userEvent.selectOptions(picker, "codex");
    await userEvent.selectOptions(picker, "goose");
    await act(async () => pending.get("goose")!(keyedRow("goose", OTHER_CREDENTIAL_ID)));
    await act(async () => pending.get("codex")!(keyedRow("codex", OTHER_CREDENTIAL_ID)));

    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
    ], [0]);
  });

  /** A list the main VM has not stored yet. */
  const listing = {
    state: "credential_derived" as const,
    choices: [],
    userListed: true,
    freshness: "unavailable" as const,
    reason: "listing" as const,
  };
  /** `keyedRow` while `key`'s list is being made, in the roster's shape: the row's own catalog is
   *  the default key's list, and each key's list is in its credential choice. */
  const listingRow = (name: string, key: string, named?: string): AgentRosterEntry => {
    const row = keyedRow(name, named);
    return {
      ...row,
      ...(key === CREDENTIAL_ID ? { modelCatalog: listing } : {}),
      credentialChoices: row.credentialChoices?.map((choice) =>
        choice.credentialId === key ? { ...choice, modelCatalog: listing } : choice),
    };
  };
  /** A goose card on `credentialId`, holding goose's row read naming it. */
  function OnKeys({
    credentialId,
    load,
    onChange,
  }: {
    credentialId: string;
    load: (name: string, credentialId?: string) => Promise<AgentRosterEntry>;
    onChange: (targets: readonly RunTargetSelection[]) => void;
  }) {
    const [targets, setTargets] = useState<readonly RunTargetSelection[]>([
      { harness: "goose", providerModelId: "vendor/free", credentialId, credentialSource: "byo_api_key" },
    ]);
    const goose = keyedRow("goose", credentialId);
    return (
      <AgentSelector
        agents={[goose, keyedRow("aider")].map(verdictOf)}
        rows={new Map([["goose", goose]])}
        onLoadAgentModels={load}
        targets={targets}
        onTargetsChange={(next) => {
          onChange(next);
          setTargets(next);
        }}
        credentials={keys}
      />
    );
  }

  it("adds a harness on the run's non-default key from its row read naming that key (#1784 review)", async () => {
    const onChange = vi.fn();
    const load = vi.fn(async (name: string, credentialId?: string) => keyedRow(name, credentialId));
    render(<OnKeys credentialId={OTHER_CREDENTIAL_ID} load={load} onChange={onChange} />);

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");

    expect(load).toHaveBeenCalledWith("aider", OTHER_CREDENTIAL_ID);
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
        expect.objectContaining({
          harness: "aider", credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/free",
        }),
      ]),
    );
  });

  it("re-reads a pending pick naming the key a switch moved the cards to meanwhile (#1784 review)", async () => {
    const onChange = vi.fn();
    const waiting: Array<() => void> = [];
    // The pick's first read names the default key and waits; every other read answers.
    const load = vi.fn((name: string, credentialId?: string) =>
      name === "aider" && credentialId === CREDENTIAL_ID
        ? new Promise<AgentRosterEntry>((settle) =>
          waiting.push(() => settle(keyedRow(name, credentialId))))
        : Promise.resolve(keyedRow(name, credentialId)));
    render(<OnKeys credentialId={CREDENTIAL_ID} load={load} onChange={onChange} />);

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "goose route" }),
      OTHER_CREDENTIAL_ID,
    );
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
      ]),
    );
    await act(async () => waiting.splice(0).forEach((answer) => answer()));

    await waitFor(() => expect(load).toHaveBeenCalledWith("aider", OTHER_CREDENTIAL_ID));
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith([
        expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
        expect.objectContaining({
          harness: "aider", credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/free",
        }),
      ]),
    );
  });

  it("keeps naming the run's key while a pick waits on its listing (#1784 review)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      installFakeEventSource();
      const { Wrapper } = liveWrapper();
      const onChange = vi.fn();
      let aiderReads = 0;
      // Aider's first read finds the run's key's stored list still being made.
      const load = vi.fn(async (name: string, credentialId?: string) =>
        name === "aider" && ++aiderReads === 1
          ? listingRow(name, OTHER_CREDENTIAL_ID, credentialId)
          : keyedRow(name, credentialId));
      render(
        <Wrapper>
          <OnKeys credentialId={OTHER_CREDENTIAL_ID} load={load} onChange={onChange} />
        </Wrapper>,
      );

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
      expect(await screen.findByText(/main VM is listing/)).toBeVisible();
      const subjects = streamSubjects();
      expect(subjects).toEqual([expect.stringMatching(/^listings:/)]);
      await act(async () => {
        emitChange(subjects);
        await vi.advanceTimersByTimeAsync(1);
      });

      // The retry the listing event starts names the same key, not the preferred one.
      expect(load.mock.calls.filter(([name]) => name === "aider")).toEqual([
        ["aider", OTHER_CREDENTIAL_ID],
        ["aider", OTHER_CREDENTIAL_ID],
      ]);
      await waitFor(() =>
        expect(onChange).toHaveBeenLastCalledWith([
          expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
          expect.objectContaining({
            harness: "aider", credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/free",
          }),
        ]),
      );
    } finally {
      vi.useRealTimers();
      vi.unstubAllGlobals();
    }
  });

  it("ends a pick's listing wait when a switch moves the cards to another key (#1784 review)", async () => {
    try {
      installFakeEventSource();
      const { Wrapper } = liveWrapper();
      const onChange = vi.fn();
      // The default key's aider list is still being made and never lands, so every aider read
      // carries it as the row's catalog; the other key's list is ready.
      const load = vi.fn(async (name: string, credentialId?: string) =>
        name === "aider"
          ? listingRow(name, CREDENTIAL_ID, credentialId)
          : keyedRow(name, credentialId));
      render(
        <Wrapper>
          <OnKeys credentialId={CREDENTIAL_ID} load={load} onChange={onChange} />
        </Wrapper>,
      );

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
      expect(await screen.findByText(/main VM is listing/)).toBeVisible();
      await userEvent.selectOptions(
        screen.getByRole("combobox", { name: "goose route" }),
        OTHER_CREDENTIAL_ID,
      );

      // No listing event arrives: the move alone ends the wait, so the pick reads the new key.
      await waitFor(() => expect(load).toHaveBeenCalledWith("aider", OTHER_CREDENTIAL_ID));
      await waitFor(() =>
        expect(onChange).toHaveBeenLastCalledWith([
          expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
          expect.objectContaining({
            harness: "aider", credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/free",
          }),
        ]),
      );
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("reads the moved-to key when a switch lands before a pick's read reports a listing (#1784 review)", async () => {
    try {
      installFakeEventSource();
      const { Wrapper } = liveWrapper();
      const onChange = vi.fn();
      let answer: () => void = () => undefined;
      // The default key's aider list is still being made; its read stays out until the switch has
      // moved the cards. The other key's list is ready.
      const load = vi.fn((name: string, credentialId?: string) =>
        name !== "aider"
          ? Promise.resolve(keyedRow(name, credentialId))
          : credentialId === CREDENTIAL_ID
            ? new Promise<AgentRosterEntry>((settle) => {
              answer = () => settle(listingRow(name, CREDENTIAL_ID, credentialId));
            })
            : Promise.resolve(listingRow(name, CREDENTIAL_ID, credentialId)));
      render(
        <Wrapper>
          <OnKeys credentialId={CREDENTIAL_ID} load={load} onChange={onChange} />
        </Wrapper>,
      );

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
      await userEvent.selectOptions(
        screen.getByRole("combobox", { name: "goose route" }),
        OTHER_CREDENTIAL_ID,
      );
      await waitFor(() =>
        expect(onChange).toHaveBeenLastCalledWith([
          expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
        ]));
      answer();

      // No listing event arrives: the pick sees the cards moved and reads their new key.
      await waitFor(() => expect(load).toHaveBeenCalledWith("aider", OTHER_CREDENTIAL_ID));
      await waitFor(() =>
        expect(onChange).toHaveBeenLastCalledWith([
          expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
          expect.objectContaining({ harness: "aider", credentialId: OTHER_CREDENTIAL_ID }),
        ]),
      );
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
