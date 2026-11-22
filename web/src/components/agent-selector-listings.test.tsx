import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";
import { emitChange, installFakeEventSource, liveWrapper, markReady } from "@/lib/live-events.test-support";

import { AgentSelector } from "./agent-selector";
import { OTHER_CREDENTIAL_ID, model, openRouterAgent, selectorRoster } from "./agent-selector.test-support";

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

/** A fresh credential listing of one model displayed as `name`, with the API's extra fields
 *  and the model's price observed at `priceAt`. */
function listing(name: string, extra: Record<string, unknown> = {}, priceAt?: string) {
  const base = model("acme-model");
  const price = { ...base.price, observedAt: priceAt ?? base.price.observedAt };
  const item = { ...base, harborModelName: PROVIDER_MODEL_ID, provider: "cheaperinference", price };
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

  /** A roster read after the held listing replaces the read already asking again. */
  it("shows the newer read when the roster is read while a listing is asked again (PR 2552)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const stale = deferred<ReturnType<typeof listing>>();
    const refreshed = deferred<ReturnType<typeof listing>>();
    const load = vi
      .fn()
      // Its price was observed 23 h 59 min ago, so the list ages out one minute after it loads.
      .mockResolvedValueOnce(
        listing(
          "held",
          { observedAt: "2026-11-21T10:00:00Z", freshUntil: new Date(Date.now() + 3_600_000).toISOString() },
          new Date(Date.now() - (24 * 60 - 1) * 60_000).toISOString(),
        ),
      )
      .mockReturnValueOnce(stale.promise)
      .mockReturnValueOnce(refreshed.promise);
    const onListings = vi.fn();
    const selector = (observedAt: string) => (
      <AgentSelector
        {...selectorRoster([routedAt(observedAt)])}
        targets={[OWN_KEY_TARGET]}
        onTargetsChange={vi.fn()}
        loadCredentialModels={load}
        onCredentialListingsChange={onListings}
      />
    );

    const view = render(selector("2026-11-21T10:00:00Z"));
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(shownName(onListings)).toBe("held"));

    // The held list reaches its freshness deadline and is asked again; that read stays open.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(62_000);
    });
    expect(load).toHaveBeenCalledTimes(2);

    // A refresh reaches the roster: the open read began before it, so a new read replaces it.
    view.rerender(selector("2026-11-21T12:00:00Z"));
    await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
    // A newer roster snapshot cancels the older request.
    expect((load.mock.calls[1][1] as AbortSignal).aborted).toBe(true);
    await act(async () => {
      refreshed.settle(listing("refreshed", { observedAt: "2026-11-21T12:00:00Z" }));
    });
    await waitFor(() => expect(shownName(onListings)).toBe("refreshed"));

    // The replaced read answers last and changes nothing.
    await act(async () => {
      stale.settle(listing("stale", { observedAt: "2026-11-21T10:00:00Z" }));
    });
    expect(shownName(onListings)).toBe("refreshed");
  });
});
