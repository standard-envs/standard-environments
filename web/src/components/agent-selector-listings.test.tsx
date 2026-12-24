import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentModelCatalog, AgentRosterEntry, RunTargetSelection } from "@/contracts";
import type { CredentialModelListing } from "@/data/client";
import { nextPickerReadSequence } from "@/data/client";
import { verdictOf } from "@/data/roster.test-support";
import { catalogUnavailableText, rosterWithListings } from "@/lib/harness-routing";
import { byokModelOptionsWithListings } from "@/lib/model-search";
import { emitChange, installFakeEventSource, liveWrapper, markReady } from "@/lib/live-events.test-support";

import { AgentSelector } from "./agent-selector";
import type { LoadCredentialModels } from "./openrouter-model-combobox";
import { runTargetRefusal } from "./run-setup";
import { CREDENTIAL_ID, OTHER_CREDENTIAL_ID, model, openRouterAgent, selectorRoster } from "./agent-selector.test-support";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const PROVIDER_MODEL_ID = "cheaperinference/acme-model";
const OWN_KEY_TARGET: RunTargetSelection = {
  harness: "goose",
  providerModelId: PROVIDER_MODEL_ID,
  gateway: "litellm",
  credentialId: OTHER_CREDENTIAL_ID,
  credentialSource: "byo_api_key",
};

/** A goose roster whose own-key route the roster read at `observedAt`. */
function routedAt(observedAt?: string): AgentRosterEntry {
  return {
    ...openRouterAgent("goose", []),
    credentialProvider: undefined,
    satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined,
    modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
    modelRoutes: [
      {
        provider: "cheaperinference",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialLabel: "Personal CI",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: [PROVIDER_MODEL_ID], freshness: "fresh", observedAt },
      },
    ],
  };
}

/** A fresh credential listing of one model displayed as `name`. */
function listing(name: string, extra: Record<string, unknown> = {}) {
  const item = { ...model("acme-model"), harborModelName: PROVIDER_MODEL_ID, provider: "cheaperinference" };
  return { items: [{ ...item, displayName: name }], total: 1, freshness: "fresh", ...extra };
}

/** A read the test settles itself, so it can finish after a newer read did. */
function deferred<T>() {
  let settle: (value: T) => void = () => {};
  const promise = new Promise<T>((resolve) => {
    settle = resolve;
  });
  return { promise, settle };
}

/** The name of the model the picker last reported for the own key, undefined before any. */
function shownName(onListings: ReturnType<typeof vi.fn>): string | undefined {
  const lastMap = onListings.mock.lastCall?.[0] as Map<string, { items: { displayName: string }[] }> | undefined;
  return lastMap?.get(OTHER_CREDENTIAL_ID)?.items[0]?.displayName;
}

describe("AgentSelector credential listings in flight", () => {
  it("waits for a listing event instead of polling a stored failure", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    const load = vi.fn()
      .mockResolvedValueOnce({ items: [], total: 0, freshness: "unavailable", reason: "provider_timeout" })
      .mockResolvedValue(listing("recovered"));
    const onListings = vi.fn();
    render(
      <Wrapper>
        <AgentSelector
          {...selectorRoster([routedAt()])}
          targets={[OWN_KEY_TARGET]}
          onTargetsChange={vi.fn()}
          devUserId="dev-contributor"
          loadCredentialModels={load}
          onCredentialListingsChange={onListings}
        />
      </Wrapper>,
    );
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
    await act(async () => markReady());
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(load).toHaveBeenCalledTimes(1);
    await act(async () => emitChange(["listings:dev-contributor"]));
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(shownName(onListings)).toBe("recovered"));
  });

  /** A listings frame replaces the read in flight, whose late answer must not be shown. */
  it("shows the newer read when a listings frame replaces one that settles last (PR 2552)", async () => {
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    const first = deferred<ReturnType<typeof listing>>();
    const load = vi
      .fn()
      .mockReturnValueOnce(first.promise)
      .mockResolvedValue(listing("newer"));
    const onListings = vi.fn();

    render(
      <Wrapper>
        <AgentSelector
          {...selectorRoster([routedAt()])}
          targets={[OWN_KEY_TARGET]}
          onTargetsChange={vi.fn()}
          devUserId="dev-contributor"
          loadCredentialModels={load}
          onCredentialListingsChange={onListings}
        />
      </Wrapper>,
    );
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
    await act(async () => {
      markReady();
    });

    // A sweep or Refresh models stores a new group list while the first read is open.
    await act(async () => {
      emitChange(["listings:dev-contributor"]);
    });
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
    // The listing event cancels the older request.
    expect((load.mock.calls[0][1] as AbortSignal).aborted).toBe(true);
    await waitFor(() => expect(shownName(onListings)).toBe("newer"));

    // The replaced read answers last, with the list it began from.
    await act(async () => {
      first.settle(listing("older"));
    });
    expect(shownName(onListings)).toBe("newer");
  });

  /** A newer roster read prompts another listing read after an event read settles. */
  it("shows the newer read when a roster refresh lands during a live listing read (PR 2552)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    const stale = deferred<ReturnType<typeof listing>>();
    const refreshed = deferred<ReturnType<typeof listing>>();
    const load = vi
      .fn()
      // The listing itself expires one minute after it loads.
      .mockResolvedValueOnce(
        listing("held", { observedAt: "2026-11-21T10:00:00Z", freshUntil: new Date(Date.now() + 60_000).toISOString() }),
      )
      .mockReturnValueOnce(stale.promise)
      .mockReturnValueOnce(refreshed.promise);
    const onListings = vi.fn();
    const selector = (observedAt: string) => (
      <AgentSelector
        {...selectorRoster([routedAt(observedAt)])}
        targets={[OWN_KEY_TARGET]}
        onTargetsChange={vi.fn()}
        devUserId="dev-contributor"
        loadCredentialModels={load}
        onCredentialListingsChange={onListings}
      />
    );

    const view = render(<Wrapper>{selector("2026-11-21T10:00:00Z")}</Wrapper>);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(shownName(onListings)).toBe("held"));
    await act(async () => markReady());

    // The one-shot expiry marks the held listing stale without rereading it.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(62_000);
    });
    expect(load).toHaveBeenCalledTimes(1);
    const expired = onListings.mock.lastCall?.[0] as Map<string, { freshness: string }>;
    expect(expired.get(OTHER_CREDENTIAL_ID)?.freshness).toBe("stale");

    await act(async () => emitChange(["listings:dev-contributor"]));
    expect(load).toHaveBeenCalledTimes(2);

    // The roster refresh lands while the event-triggered read is still open.
    view.rerender(<Wrapper>{selector("2026-11-21T12:00:00Z")}</Wrapper>);
    // The newer roster cancels the in-flight read and starts its replacement.
    await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
    // A newer roster snapshot cancels the older request.
    expect((load.mock.calls[1][1] as AbortSignal).aborted).toBe(true);
    await act(async () => {
      refreshed.settle(listing("refreshed", { observedAt: "2026-11-21T12:00:00Z" }));
    });
    await waitFor(() => expect(shownName(onListings)).toBe("refreshed"));
    await act(async () => {
      stale.settle(listing("stale", { observedAt: "2026-11-21T10:00:00Z" }));
    });
    expect(shownName(onListings)).toBe("refreshed");
  });
});

describe("AgentSelector keeps a picked model across own keys (T14b)", () => {
  const BOTH = ["vendor/a", "vendor/b"];

  /** An own-key route on `credentialId` whose roster read listed `choices` at `observedAt`. */
  function keyRoute(credentialId: string, label: string, choices: string[], observedAt = "2026-08-24T12:00:00Z") {
    return {
      provider: "openrouter" as const,
      credentialId,
      credentialLabel: label,
      gateway: "litellm" as const,
      catalog: { state: "gateway_proven" as const, choices, freshness: "fresh" as const, observedAt },
    };
  }

  /** A goose row with two own keys; the second offers `secondChoices`. */
  function twoKeys(secondChoices = BOTH, observedAt?: string): AgentRosterEntry {
    return {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [] },
      modelRoutes: [
        keyRoute(CREDENTIAL_ID, "First", BOTH, observedAt),
        keyRoute(OTHER_CREDENTIAL_ID, "Second", secondChoices, observedAt),
      ],
    };
  }

  const picked: RunTargetSelection = {
    harness: "goose",
    gateway: "litellm",
    providerModelId: "vendor/b",
    credentialId: CREDENTIAL_ID,
    credentialSource: "byo_api_key",
  };

  /** A fresh listing per key: the second key lists only `secondIds`. */
  function listings(secondIds: string[]) {
    return vi.fn(async (credentialId: string) => {
      const ids = credentialId === OTHER_CREDENTIAL_ID ? secondIds : BOTH;
      return { items: ids.map((id) => model(id)), total: ids.length, freshness: "fresh" as const, liveAccountCatalog: true };
    });
  }

  it("keeps the saved spelling and effort on reselect without lending tiers to the other key", () => {
    const item = { ...model("vendor/b"), efforts: ["high", "low"], defaultEffort: "low" };
    const first = keyRoute(CREDENTIAL_ID, "First", ["vendor/b"]);
    const row: AgentRosterEntry = {
      ...twoKeys(),
      launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: [], source: "cli_flag",
        gatewayProviders: ["openrouter"], required: true }],
      modelRoutes: [
        { ...first, catalog: { ...first.catalog, models: [item] } },
        keyRoute(OTHER_CREDENTIAL_ID, "Second", [item.harborModelName]),
      ],
    };
    const target = { ...picked, providerModelId: item.harborModelName, credentialSource: undefined,
      options: { reasoning_effort: "high" } };
    const onChange = vi.fn();
    const props = { ...selectorRoster([row]), onTargetsChange: onChange };
    const view = render(<AgentSelector {...props} targets={[target]} />);
    const effort = screen.getByRole("combobox", { name: "goose reasoning effort" });
    expect(effort).toHaveValue("high");
    expect(within(effort).getByRole("option", { name: "low" })).toBeEnabled();
    fireEvent.click(screen.getByRole("option", { name: /Display vendor\/b/, selected: true }));
    expect(onChange.mock.lastCall?.[0]).toMatchObject([{
      providerModelId: "openrouter/vendor/b", credentialId: CREDENTIAL_ID, gateway: "litellm",
      credentialSource: "byo_api_key", options: { reasoning_effort: "high" }, modelFreshness: "fresh",
    }]);
    view.rerender(<AgentSelector {...props} targets={[{ ...target, credentialId: OTHER_CREDENTIAL_ID, options: undefined }]} />);
    expect(screen.queryByRole("combobox", { name: "goose reasoning effort" })).toBeNull();
  });

  it("keeps a bare model id the second key lists under its harbor name", async () => {
    const load = listings(BOTH);
    const onChange = vi.fn();
    render(<AgentSelector {...selectorRoster([twoKeys()])} targets={[picked]} onTargetsChange={onChange} loadCredentialModels={load} />);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "goose route" }), `byok:${OTHER_CREDENTIAL_ID}`);
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    expect(onChange.mock.lastCall?.[0]).toEqual([
      expect.objectContaining({ credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/b" }),
    ]);
    // The move names the card whose key the user picked, so the launcher saves it (PR 2707 IkB-).
    expect(onChange.mock.lastCall?.[1]).toEqual([0]);
  });

  it("keeps a model the second key does not list instead of swapping in its first model", async () => {
    const load = listings(["vendor/a"]);
    const onChange = vi.fn();
    render(<AgentSelector {...selectorRoster([twoKeys(["vendor/a"])])} targets={[picked]} onTargetsChange={onChange} loadCredentialModels={load} />);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "goose route" }), `byok:${OTHER_CREDENTIAL_ID}`);
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    expect(onChange.mock.lastCall?.[0]).toEqual([
      expect.objectContaining({ credentialId: OTHER_CREDENTIAL_ID, providerModelId: "vendor/b" }),
    ]);
  });

  it("marks a kept pick the own key does not list as not offered (PR 2688 r3)", () => {
    const gone = { ...OWN_KEY_TARGET, providerModelId: "cheaperinference/gone" };
    render(<AgentSelector {...selectorRoster([routedAt()])} targets={[gone]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).toHaveTextContent(
      "Selected model — not offered",
    );
    cleanup();
    render(<AgentSelector {...selectorRoster([routedAt()])} targets={[OWN_KEY_TARGET]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).toHaveTextContent("✓ Selected model");
  });

  it("marks a platform-gateway pick a whole gateway list lacks as not offered, never one past a cut page (PR 2707 r1)", () => {
    const gone: RunTargetSelection = { harness: "goose", providerModelId: "vendor/gone", gateway: "litellm" };
    const list: AgentModelCatalog = { state: "gateway_proven", choices: [], freshness: "fresh", models: [model("vendor/gw")] };
    const whole: AgentRosterEntry = { ...routedAt(), modelRoutes: [{ gateway: "litellm", catalog: list }], gatewayModels: list };
    // Run refuses this pick, so the search box says why its selection cannot run.
    expect(runTargetRefusal([whole], [gone])).toBe(
      "The platform gateway does not offer vendor/gone; pick a model it lists or another key.",
    );
    render(<AgentSelector {...selectorRoster([whole])} targets={[gone]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).toHaveTextContent(
      "Selected model — not offered",
    );
    cleanup();
    const cutList: AgentModelCatalog = { ...list, truncated: true, providerTotal: 739 };
    const cut = { ...whole, modelRoutes: [{ gateway: "litellm" as const, catalog: cutList }], gatewayModels: cutList };
    render(<AgentSelector {...selectorRoster([cut])} targets={[gone]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).not.toHaveTextContent("not offered");
    cleanup();
    // Nor a pick on a saved key no route lists, which Run refuses for that key instead (PR 2707 review).
    const unrouted: RunTargetSelection = { ...gone, credentialId: "unrouted-key" };
    expect(runTargetRefusal([whole], [unrouted])).not.toBe(
      "The platform gateway does not offer vendor/gone; pick a model it lists or another key.",
    );
    render(<AgentSelector {...selectorRoster([whole])} targets={[unrouted]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).not.toHaveTextContent("not offered");
    cleanup();
    // Nor of a keyless pick an own key lists, which Run asks a key for (PR 2707 r4).
    const keyless: RunTargetSelection = { harness: "goose", providerModelId: PROVIDER_MODEL_ID, gateway: "litellm" };
    const keyed = { ...cut, modelRoutes: [...(routedAt().modelRoutes ?? []), ...cut.modelRoutes] };
    expect(runTargetRefusal([keyed], [keyless])).toBe("Select a credential for this CheaperInference model.");
    render(<AgentSelector {...selectorRoster([keyed])} targets={[keyless]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).not.toHaveTextContent("not offered");
    cleanup();
    // A whole gateway list lacking it says no more, since Run still asks for that key (PR 2707 IvA0).
    const keyedWhole = { ...whole, modelRoutes: [...(routedAt().modelRoutes ?? []), ...(whole.modelRoutes ?? [])] };
    expect(runTargetRefusal([keyedWhole], [keyless])).toBe("Select a credential for this CheaperInference model.");
    render(<AgentSelector {...selectorRoster([keyedWhole])} targets={[keyless]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).not.toHaveTextContent("not offered");
  });

  it("leaves an unavailable row's gateway pick unlabeled, since Run names the row's own reason (PR 2707 r4)", () => {
    const gone: RunTargetSelection = { harness: "goose", providerModelId: "vendor/gone", gateway: "litellm" };
    const list: AgentModelCatalog = { state: "gateway_proven", choices: [], freshness: "fresh", models: [model("vendor/gw")] };
    const down: AgentRosterEntry = {
      ...routedAt(),
      state: "unavailable",
      reason: "The harness image is being rebuilt.",
      modelRoutes: [{ gateway: "litellm", catalog: list }],
      gatewayModels: list,
    };
    expect(runTargetRefusal([down], [gone])).toBe("The harness image is being rebuilt.");
    render(<AgentSelector {...selectorRoster([down])} targets={[gone]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).not.toHaveTextContent("not offered");
  });

  it("says a gateway list that cannot prove absence has not loaded, never that it lacks the pick (PR 2707 r2)", () => {
    const gone: RunTargetSelection = { harness: "goose", providerModelId: "vendor/gone", gateway: "litellm" };
    /** A roster row whose gateway list is paired with its platform route (agents.py `model_routes`). */
    const withList = (catalog: AgentModelCatalog): AgentRosterEntry => ({
      ...routedAt(),
      modelRoutes: [{ gateway: "litellm", catalog }],
      gatewayModels: catalog,
    });
    const smokeOnly = withList({ state: "gateway_proven", choices: ["vendor/smoke"] });
    const unread = withList({ state: "gateway_proven", choices: [], freshness: "unavailable", reason: "cache_expired" });
    // A gateway that is off sends no list and no platform route; the harness still runs on a sign-in.
    const off: AgentRosterEntry = { ...routedAt(), modelRoutes: [], gatewayModels: undefined };
    expect(runTargetRefusal([smokeOnly], [gone])).toBe(
      "The platform gateway's model list has not loaded; try again shortly or pick another key.",
    );
    expect(runTargetRefusal([unread], [gone])).toBe(
      `The platform gateway: ${catalogUnavailableText("cache_expired")}`,
    );
    expect(runTargetRefusal([off], [gone])).toBe(
      "The platform gateway is not available on this harness; pick another key.",
    );
    for (const row of [smokeOnly, unread, off]) {
      render(<AgentSelector {...selectorRoster([row])} targets={[gone]} onTargetsChange={() => {}} />);
      expect(screen.getByRole("status", { name: "goose model selection" })).not.toHaveTextContent("not offered");
      cleanup();
    }
  });

  it("does not mark a pick not offered when the key's catalog could not be read (PR 2688 r5)", () => {
    const row = routedAt();
    const unread = {
      ...row,
      modelRoutes: row.modelRoutes?.map((route) => ({
        ...route,
        catalog: { state: "gateway_proven" as const, choices: [], freshness: "unavailable" as const, reason: "provider_timeout" as const },
      })),
    };
    render(<AgentSelector {...selectorRoster([unread])} targets={[OWN_KEY_TARGET]} onTargetsChange={() => {}} />);
    expect(screen.getByRole("status", { name: "goose model selection" })).not.toHaveTextContent("not offered");
  });

  it("asks each key again when a later roster row lands", async () => {
    const load = vi.fn<LoadCredentialModels>(async () => ({
      items: BOTH.map((id) => model(id)),
      total: 2,
      freshness: "fresh" as const,
      liveAccountCatalog: true,
      observedAt: "2026-08-24T12:00:01Z",
    }));
    /** The page: a raw roster row overlaid with the selector's own listings. */
    function Page() {
      const [raw, setRaw] = useState(twoKeys());
      const [shown, setShown] = useState<ReadonlyMap<string, CredentialModelListing>>(new Map());
      const rows = rosterWithListings([raw], shown);
      return (
        <>
          <button onClick={() => setRaw({ ...twoKeys(BOTH, "2026-08-24T12:00:02Z"), clientReadSequence: nextPickerReadSequence() })}>
            new row
          </button>
          <AgentSelector
            agents={[verdictOf(raw)]}
            rows={new Map(rows.map((row) => [row.name, row]))}
            targets={[picked]}
            onTargetsChange={() => {}}
            onLoadAgentModels={async () => raw}
            loadCredentialModels={load}
            onCredentialListingsChange={setShown}
          />
        </>
      );
    }
    render(<Page />);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole("button", { name: "new row" }));
    await waitFor(() => expect(load).toHaveBeenCalledTimes(4));
    // The later row rereads each key, not one key twice (PR 2688 r1).
    expect(load.mock.calls.slice(2).map(([credentialId]) => credentialId).sort()).toEqual(
      [CREDENTIAL_ID, OTHER_CREDENTIAL_ID].sort(),
    );
  });
});

describe("AgentSelector with a saved pick its card list cannot judge (STA-872)", () => {
  const PICK = "vendor/past-page";
  const target = { ...OWN_KEY_TARGET, providerModelId: PICK };
  const NOTE = "OpenRouter · Personal CI: The model list could not be read.";
  const CUT: Partial<AgentModelCatalog> = { choices: ["vendor/a"], truncated: true, providerTotal: 440 };
  const STALE_EMPTY: Partial<AgentModelCatalog> = { choices: [], freshness: "stale", reason: "cache_expired", providerTotal: 0 };
  const UNREAD: Partial<AgentModelCatalog> = { choices: [], freshness: undefined };

  /** The plugin page's drop-down on a card holding `catalog` for the pick's key, reading it through `load`. */
  function show(catalog: Partial<AgentModelCatalog>, load: LoadCredentialModels) {
    const row = routedAt();
    const route = row.modelRoutes![0];
    const card = { ...row, modelRoutes: [{ ...route, provider: "openrouter" as const, catalog: { ...route.catalog, ...catalog } }] };
    render(
      <AgentSelector {...selectorRoster([card])} targets={[target]} onTargetsChange={vi.fn()} loadCredentialModels={load} dropdown ownRoutesOnly />,
    );
  }

  it.each([["a cut page", CUT], ["a stale list stored empty", STALE_EMPTY]])(
    "shows the saved pick, unmarked, while the read behind %s is open",
    async (_name, catalog) => {
      const load = vi.fn<LoadCredentialModels>(() => new Promise(() => {}));
      show(catalog, load);
      await waitFor(() => expect(load).toHaveBeenCalledTimes(1));

      expect(document.body).toHaveTextContent(PICK);
      expect(document.body).not.toHaveTextContent("not offered");
      expect(document.body).not.toHaveTextContent("no model available");
      expect(screen.queryByText(NOTE)).toBeNull();
    },
  );

  it.each([["a cut page", CUT], ["a stale list stored empty", STALE_EMPTY], ["a list never read", UNREAD]])(
    "says the list could not be read when the read behind %s fails",
    async (_name, catalog) => {
      show(catalog, vi.fn<LoadCredentialModels>().mockRejectedValue(new Error("offline")));

      expect(await screen.findByText(NOTE)).toBeInTheDocument();
      expect(document.body).not.toHaveTextContent("not offered");
      expect(document.body).not.toHaveTextContent("no model available");
    },
  );

  it("keeps a rejected key's reason on its route when its card list is stored stale and empty", async () => {
    show(STALE_EMPTY, vi.fn<LoadCredentialModels>().mockResolvedValue({ items: [], total: 0, freshness: "unavailable", reason: "credential_unusable" }));

    await waitFor(() => expect(document.body).toHaveTextContent(`OpenRouter · Personal CI (${catalogUnavailableText("credential_unusable")})`));
  });

  it("adds no note when the read fails behind a card list that is already whole", async () => {
    const load = vi.fn<LoadCredentialModels>().mockRejectedValue(new Error("offline"));
    show({ choices: ["vendor/a"] }, load);
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
    await act(async () => {});

    expect(document.body).toHaveTextContent("not offered");
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it("says not offered once the whole list is read and lacks the pick", async () => {
    show(CUT, vi.fn<LoadCredentialModels>().mockResolvedValue({ items: [model("vendor/a")], total: 1, freshness: "fresh" }));

    await waitFor(() => expect(document.body).toHaveTextContent("not offered"));
    expect(screen.queryByText(NOTE)).toBeNull();
  });
});

it.each([23 * 60 + 59, 25 * 60])("keeps every stored account model selectable after price age %s minutes", async (ageMinutes) => {
  vi.useFakeTimers();
  const items = Array.from({ length: 201 }, (_, index) => {
    const item = model(`vendor/model-${index}`);
    return { ...item, price: { ...item.price, observedAt: new Date(Date.now() - ageMinutes * 60_000).toISOString() } };
  });
  const routed = routedAt();
  const route = routed.modelRoutes![0]!;
  const row: AgentRosterEntry = {
    ...routed,
    modelRoutes: [{
      ...route, provider: "openrouter",
      catalog: { ...route.catalog, choices: items.slice(0, 200).map((item) => item.providerModelId) },
    }],
  };
  const target = { ...OWN_KEY_TARGET, providerModelId: items[0]!.providerModelId };
  const load = vi.fn().mockResolvedValue({ items, total: items.length, freshness: "fresh", liveAccountCatalog: false });
  const onListings = vi.fn();
  render(<AgentSelector {...selectorRoster([row])} targets={[target]} onTargetsChange={vi.fn()} loadCredentialModels={load} onCredentialListingsChange={onListings} />);
  await act(async () => {});
  expect(load).toHaveBeenCalledTimes(1);
  const read = () => onListings.mock.lastCall![0] as ReadonlyMap<string, CredentialModelListing>;
  expect(byokModelOptionsWithListings(row, read()).some((option) => option.providerModelId === items[200]!.harborModelName && option.available)).toBe(true);
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(read().get(OTHER_CREDENTIAL_ID)?.freshness).toBe("fresh");
  expect(byokModelOptionsWithListings(row, read()).some((option) => option.providerModelId === items[200]!.harborModelName && option.available)).toBe(true);
  expect(load).toHaveBeenCalledTimes(1);
});
