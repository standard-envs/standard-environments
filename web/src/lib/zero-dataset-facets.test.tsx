import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "./zero-connection";
import { ZeroReadProvider, useZeroDatasetFacets } from "./zero-reads";
import { resetSync, sync } from "./zero-reads.test-support";

vi.mock("@/lib/identity", /** Reuse shared Zero read test identity mock. */ async () =>
  (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", /** Reuse shared Zero schema mock. */ async () =>
  (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", /** Reuse shared Zero query mocks. */ async () =>
  (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", /** Reuse shared Zero client mock. */ async () =>
  (await import("./zero-reads.test-support")).zeroModule);

afterEach(resetSync);

const BASE_PUBLICATION = {
  datasetId: "11111111-1111-4111-8111-111111111111",
  name: "a/b",
  notices: [],
  dataset: { datasetId: "11111111-1111-4111-8111-111111111111", name: "a/b", org: "a", taskCount: 1 },
  facetPairs: [
    {
      pairId: 1,
      datasetId: "11111111-1111-4111-8111-111111111111",
      domainKey: "mathematics",
      domainLabel: "Mathematics",
      capabilityKey: "tool_api_use",
      capabilityLabel: "Tool & API Use",
    },
  ],
  facetCounts: [
    {
      countId: 1,
      datasetId: "11111111-1111-4111-8111-111111111111",
      domainKey: "mathematics",
      capabilityKey: null,
      taskCount: 5,
    },
  ],
  staleMarks: [] as Array<{ markId: number; datasetId: string }>,
  countStaleMarks: [] as Array<{ markId: number; datasetId: string }>,
  viewerOnlyStaleMarks: [] as Array<{ markId: number; datasetId: string }>,
};

it("composes the Library facets snapshot only once all three views complete and releases them on unmount", /** Verify `useZeroDatasetFacets` stays pending until all three queries settle and cleans up every view. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: "sync-jwt" })));
  /** Render the current facet snapshot state. */
  function Probe() {
    const snapshot = useZeroDatasetFacets(true);
    return <span data-testid="facets">{snapshot === ZERO_PENDING ? "pending" : JSON.stringify(snapshot)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(/** Wait for all three backing facet subscriptions to open. */ () => expect(sync.listeners).toHaveLength(3));
    expect(screen.getByTestId("facets")).toHaveTextContent("pending");
    await act(/** Complete atomic publication facets and taxonomy stamp (2 of 3). */ async () => {
      sync.listeners[0]([BASE_PUBLICATION], "complete");
      sync.listeners[1]({ id: true, facetsTaxonomyVersion: "v1", facetCountsTaxonomyVersion: "v1", viewerOnlyFacetCountsReady: true }, "complete");
    });
    expect(screen.getByTestId("facets")).toHaveTextContent("pending");
    await act(/** Completing the third view emits the composed snapshot. */ async () => {
      sync.listeners[2](0, "complete");
    });
    await waitFor(/** Composed snapshot carries taxonomyVersion, countsTaxonomyVersion, pairs, counts, and zero stale/viewer-only flags. */ () =>
      expect(screen.getByTestId("facets")).toHaveTextContent('"taxonomyVersion":"v1"'),
    );
    expect(screen.getByTestId("facets")).toHaveTextContent('"countsTaxonomyVersion":"v1"');
    expect(screen.getByTestId("facets")).toHaveTextContent('"taskCount":5');
    expect(screen.getByTestId("facets")).toHaveTextContent('"hasStaleMarks":false');
    expect(screen.getByTestId("facets")).toHaveTextContent('"hasCountStaleMarks":false');
    expect(screen.getByTestId("facets")).toHaveTextContent('"hasViewerOnlyStaleMarks":false');
    expect(screen.getByTestId("facets")).toHaveTextContent('"viewerOnlyReady":true');
    expect(screen.getByTestId("facets")).toHaveTextContent('"viewerOnlyMemberCount":0');
    await act(/** Adding a stale mark on the atomic publication row flips hasStaleMarks to true. */ async () => {
      sync.listeners[0]([{ ...BASE_PUBLICATION, staleMarks: [{ markId: 1, datasetId: BASE_PUBLICATION.datasetId }] }], "complete");
    });
    await waitFor(/** Stale mark is surfaced for REST fallback. */ () =>
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasStaleMarks":true'),
    );
    await act(/** Adding a count-only stale mark flips hasCountStaleMarks to true without flagging pairs. */ async () => {
      sync.listeners[0]([{ ...BASE_PUBLICATION, countStaleMarks: [{ markId: 2, datasetId: BASE_PUBLICATION.datasetId }] }], "complete");
    });
    await waitFor(/** Count stale mark is surfaced independently of pair stale marks. */ () => {
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasStaleMarks":false');
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasCountStaleMarks":true');
    });
    await act(/** Adding a viewer-only stale mark flips hasViewerOnlyStaleMarks to true. */ async () => {
      sync.listeners[0]([{ ...BASE_PUBLICATION, viewerOnlyStaleMarks: [{ markId: 3, datasetId: BASE_PUBLICATION.datasetId }] }], "complete");
    });
    await waitFor(/** Viewer-only stale mark is surfaced for REST fallback. */ () => {
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasCountStaleMarks":false');
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasViewerOnlyStaleMarks":true');
    });
  } finally {
    view.unmount();
  }
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
});

it("shares one set of Library facet views across concurrent consumers and releases them only when the last unmounts", /** Verify `useDatasetFacets` and `useDatasets` share 3 materialized views total, including late joiners. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: "sync-jwt" })));
  /** Render one consumer's snapshot readout. */
  function Consumer({ label, enabled }: { label: string; enabled: boolean }) {
    const snapshot = useZeroDatasetFacets(enabled);
    return <span data-testid={label}>{snapshot === ZERO_PENDING ? "pending" : JSON.stringify(snapshot)}</span>;
  }
  const view = render(
    <ZeroReadProvider>
      <Consumer label="facets" enabled />
      <Consumer label="cards" enabled={false} />
    </ZeroReadProvider>,
  );
  try {
    await waitFor(/** Wait for the first consumer to materialize the three shared views. */ () => expect(sync.listeners).toHaveLength(3));
    await act(/** Hydrate the shared snapshot via the first consumer. */ async () => {
      sync.listeners[0]([BASE_PUBLICATION], "complete");
      sync.listeners[1]({ id: true, facetsTaxonomyVersion: "v1", facetCountsTaxonomyVersion: "v1" }, "complete");
      sync.listeners[2](0, "complete");
    });
    await waitFor(/** First consumer receives the hydrated snapshot. */ () =>
      expect(screen.getByTestId("facets")).toHaveTextContent('"taskCount":5'),
    );

    // Enabling a second consumer after hydration reuses the 3 existing views and receives the cached snapshot immediately.
    view.rerender(
      <ZeroReadProvider>
        <Consumer label="facets" enabled />
        <Consumer label="cards" enabled />
      </ZeroReadProvider>,
    );
    await waitFor(/** Second consumer receives the already-hydrated snapshot without opening extra views. */ () =>
      expect(screen.getByTestId("cards")).toHaveTextContent('"taskCount":5'),
    );
    expect(sync.listeners).toHaveLength(3);

    // Live poke reaches both consumers through the shared views.
    await act(/** Deliver an updated count through the shared facets view. */ async () => {
      sync.listeners[0](
        [{ ...BASE_PUBLICATION, facetCounts: [{ ...BASE_PUBLICATION.facetCounts[0], taskCount: 9 }] }],
        "complete",
      );
    });
    await waitFor(/** Both consumers observe the live update. */ () => {
      expect(screen.getByTestId("facets")).toHaveTextContent('"taskCount":9');
      expect(screen.getByTestId("cards")).toHaveTextContent('"taskCount":9');
    });

    // Disabling the second consumer keeps the shared views alive for the first.
    view.rerender(
      <ZeroReadProvider>
        <Consumer label="facets" enabled />
        <Consumer label="cards" enabled={false} />
      </ZeroReadProvider>,
    );
    expect(sync.unsubscribe).not.toHaveBeenCalled();
    expect(sync.destroy).not.toHaveBeenCalled();
  } finally {
    view.unmount();
  }
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
});

it("clears cached facet state on an unknown transition so late joiners and peer updates cannot see a torn snapshot", /** Verify dropping facetsView to unknown clears publications/counts/stale marks until facetsView completes again. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: "sync-jwt" })));
  /** Render one consumer's snapshot readout. */
  function Consumer({ label, enabled }: { label: string; enabled: boolean }) {
    const snapshot = useZeroDatasetFacets(enabled);
    return <span data-testid={label}>{snapshot === ZERO_PENDING ? "pending" : JSON.stringify(snapshot)}</span>;
  }
  const view = render(
    <ZeroReadProvider>
      <Consumer label="first" enabled />
      <Consumer label="late" enabled={false} />
    </ZeroReadProvider>,
  );
  try {
    await waitFor(/** Wait for all three backing views to subscribe. */ () => expect(sync.listeners).toHaveLength(3));
    await act(/** Hydrate all three backing views at v1. */ async () => {
      sync.listeners[0]([BASE_PUBLICATION], "complete");
      sync.listeners[1]({ id: true, facetsTaxonomyVersion: "v1", facetCountsTaxonomyVersion: "v1" }, "complete");
      sync.listeners[2](0, "complete");
    });
    await waitFor(/** First consumer receives the v1 snapshot. */ () =>
      expect(screen.getByTestId("first")).toHaveTextContent('"taskCount":5'),
    );

    // Transition facetsView back to unknown and mount a late consumer: cached state must be cleared.
    await act(/** Drop facetsView to unknown while peer views remain complete. */ async () => {
      sync.listeners[0]([BASE_PUBLICATION], "unknown");
    });
    view.rerender(
      <ZeroReadProvider>
        <Consumer label="first" enabled />
        <Consumer label="late" enabled />
      </ZeroReadProvider>,
    );
    expect(screen.getByTestId("late")).toHaveTextContent("pending");

    // A peer view advancing to v2 while facetsView is still unknown must not emit a torn v2/v1 snapshot.
    await act(/** Advance stateView to v2 before facetsView completes again. */ async () => {
      sync.listeners[1]({ id: true, facetsTaxonomyVersion: "v2", facetCountsTaxonomyVersion: "v2" }, "complete");
    });
    expect(screen.getByTestId("late")).toHaveTextContent("pending");
    expect(screen.getByTestId("first")).not.toHaveTextContent('"countsTaxonomyVersion":"v2"');

    // Once facetsView completes with v2 counts, both consumers receive the coherent v2 snapshot.
    await act(/** Re-complete facetsView with refreshed counts. */ async () => {
      sync.listeners[0](
        [{ ...BASE_PUBLICATION, facetCounts: [{ ...BASE_PUBLICATION.facetCounts[0], taskCount: 12 }] }],
        "complete",
      );
    });
    await waitFor(/** Both consumers observe the coherent v2 snapshot with taskCount 12. */ () => {
      expect(screen.getByTestId("first")).toHaveTextContent('"taskCount":12');
      expect(screen.getByTestId("first")).toHaveTextContent('"countsTaxonomyVersion":"v2"');
      expect(screen.getByTestId("late")).toHaveTextContent('"taskCount":12');
      expect(screen.getByTestId("late")).toHaveTextContent('"countsTaxonomyVersion":"v2"');
    });
  } finally {
    view.unmount();
  }
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
});
