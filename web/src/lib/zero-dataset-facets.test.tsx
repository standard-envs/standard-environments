import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { splitSearchWords } from "@/data/dataset-facets-zero";

import { ZERO_PENDING } from "./zero-connection";
import { ZERO_SEARCH_WORDS, ZeroReadProvider, useZeroDatasetFacetCounts, useZeroDatasetFacets, useZeroDatasetSearchWords } from "./zero-reads";
import { resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", /** Reuse shared Zero read test identity mock. */ async () =>
  (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", /** Reuse shared Zero schema mock. */ async () =>
  (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", /** Reuse shared Zero query mocks. */ async () =>
  (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", /** Reuse shared Zero client mock. */ async () =>
  (await import("./zero-reads.test-support")).zeroModule);

afterEach(resetSync);

const BASE_SUMMARY_PUBLICATION = {
  datasetId: "11111111-1111-4111-8111-111111111111",
  name: "a/b",
  notices: [],
  dataset: { datasetId: "11111111-1111-4111-8111-111111111111", name: "a/b", org: "a", taskCount: 1 },
  facetSummary: {
    datasetId: "11111111-1111-4111-8111-111111111111",
    pairs: [
      ["mathematics", "Mathematics", "tool_api_use", "Tool & API Use"],
      ["mathematics", "Mathematics", null, null],
    ],
  },
  staleMarks: [] as Array<{ markId: number; datasetId: string }>,
  summaryStaleMarks: [] as Array<{ markId: number; datasetId: string }>,
  viewerOnlyStaleMarks: [] as Array<{ markId: number; datasetId: string }>,
};

const BASE_COUNT_PUBLICATION = {
  datasetId: "11111111-1111-4111-8111-111111111111",
  name: "a/b",
  notices: [],
  dataset: { datasetId: "11111111-1111-4111-8111-111111111111", name: "a/b", org: "a", taskCount: 1 },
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

it("composes the compact facet summary snapshot only once all three views complete and unpacks tuples, nulls, and stale flags", /** Verify `useZeroDatasetFacets` subscribes to `datasets.facetSummaries`, unpacks JSONB pairs, flags malformed payloads, and cleans up. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render the current facet summary snapshot state. */
  function Probe() {
    const snapshot = useZeroDatasetFacets(true);
    return <span data-testid="facets">{snapshot === ZERO_PENDING ? "pending" : JSON.stringify(snapshot)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(/** Wait for all three backing facet summary subscriptions to open. */ () => expect(sync.listeners).toHaveLength(3));
    expect(sync.queries).toContainEqual({ facetSummaries: {} });
    expect(sync.queries).not.toContainEqual({ facets: {} });
    expect(screen.getByTestId("facets")).toHaveTextContent("pending");
    await act(/** Complete summary rows and taxonomy stamps (2 of 3). */ async () => {
      sync.listeners[0]([
        BASE_SUMMARY_PUBLICATION,
        { ...BASE_SUMMARY_PUBLICATION, datasetId: "22222222-2222-4222-8222-222222222222", facetSummary: null },
      ], "complete");
      sync.listeners[1]({
        id: true,
        facetsTaxonomyVersion: "v1",
        facetSummariesTaxonomyVersion: "v1",
        viewerOnlyFacetCountsReady: true,
      }, "complete");
    });
    expect(screen.getByTestId("facets")).toHaveTextContent("pending");
    await act(/** Completing the third view emits the composed summary snapshot. */ async () => {
      sync.listeners[2](0, "complete");
    });
    await waitFor(/** Composed snapshot carries unpacked pairs, both stamps, and zero stale/malformed flags. */ () =>
      expect(screen.getByTestId("facets")).toHaveTextContent('"summariesTaxonomyVersion":"v1"'),
    );
    expect(screen.getByTestId("facets")).toHaveTextContent('"domainKey":"mathematics"');
    expect(screen.getByTestId("facets")).toHaveTextContent('"capabilityKey":null');
    expect(screen.getByTestId("facets")).toHaveTextContent('"hasStaleMarks":false');
    expect(screen.getByTestId("facets")).toHaveTextContent('"hasSummaryStaleMarks":false');
    expect(screen.getByTestId("facets")).toHaveTextContent('"hasViewerOnlyStaleMarks":false');
    expect(screen.getByTestId("facets")).toHaveTextContent('"hasMalformedSummaries":false');
    expect(screen.getByTestId("facets")).toHaveTextContent('"viewerOnlyReady":true');
    expect(screen.getByTestId("facets")).toHaveTextContent('"viewerOnlyMemberCount":0');

    await act(/** Adding a stale mark on the publication row flips hasStaleMarks to true. */ async () => {
      sync.listeners[0]([{ ...BASE_SUMMARY_PUBLICATION, staleMarks: [{ markId: 1, datasetId: BASE_SUMMARY_PUBLICATION.datasetId }] }], "complete");
    });
    await waitFor(/** Stale mark is surfaced for REST fallback. */ () =>
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasStaleMarks":true'),
    );

    await act(/** Adding a summary-only stale mark flips hasSummaryStaleMarks independently. */ async () => {
      sync.listeners[0]([{ ...BASE_SUMMARY_PUBLICATION, summaryStaleMarks: [{ markId: 2, datasetId: BASE_SUMMARY_PUBLICATION.datasetId }] }], "complete");
    });
    await waitFor(/** Summary stale mark is surfaced independently of pair stale marks. */ () => {
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasStaleMarks":false');
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasSummaryStaleMarks":true');
    });

    await act(/** Adding a viewer-only stale mark flips hasViewerOnlyStaleMarks to true. */ async () => {
      sync.listeners[0]([{ ...BASE_SUMMARY_PUBLICATION, viewerOnlyStaleMarks: [{ markId: 3, datasetId: BASE_SUMMARY_PUBLICATION.datasetId }] }], "complete");
    });
    await waitFor(/** Viewer-only stale mark is surfaced for REST fallback. */ () => {
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasSummaryStaleMarks":false');
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasViewerOnlyStaleMarks":true');
    });

    await act(/** A malformed summary tuple flags hasMalformedSummaries so REST answers safely. */ async () => {
      sync.listeners[0]([{
        ...BASE_SUMMARY_PUBLICATION,
        facetSummary: { datasetId: BASE_SUMMARY_PUBLICATION.datasetId, pairs: [["bad-tuple"]] },
      }], "complete");
    });
    await waitFor(/** Malformed summary is surfaced for REST fallback. */ () =>
      expect(screen.getByTestId("facets")).toHaveTextContent('"hasMalformedSummaries":true'),
    );
  } finally {
    view.unmount();
  }
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
});

it("shares one set of Library facet summary views across concurrent consumers and releases them only when the last unmounts", /** Verify concurrent `useZeroDatasetFacets` callers share 3 materialized views total, including late joiners. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render one consumer's snapshot readout. */
  function Consumer({ label, enabled }: { label: string; enabled: boolean }) {
    const snapshot = useZeroDatasetFacets(enabled);
    return <span data-testid={label}>{snapshot === ZERO_PENDING ? "pending" : JSON.stringify(snapshot)}</span>;
  }
  const view = render(
    <ZeroReadProvider>
      <Consumer label="first" enabled />
      <Consumer label="second" enabled={false} />
    </ZeroReadProvider>,
  );
  try {
    await waitFor(/** Wait for the first consumer to materialize the three shared views. */ () => expect(sync.listeners).toHaveLength(3));
    await act(/** Hydrate the shared summary snapshot via the first consumer. */ async () => {
      sync.listeners[0]([BASE_SUMMARY_PUBLICATION], "complete");
      sync.listeners[1]({ id: true, facetsTaxonomyVersion: "v1", facetSummariesTaxonomyVersion: "v1", viewerOnlyFacetCountsReady: true }, "complete");
      sync.listeners[2](0, "complete");
    });
    await waitFor(/** First consumer receives the hydrated snapshot. */ () =>
      expect(screen.getByTestId("first")).toHaveTextContent('"domainKey":"mathematics"'),
    );

    view.rerender(
      <ZeroReadProvider>
        <Consumer label="first" enabled />
        <Consumer label="second" enabled />
      </ZeroReadProvider>,
    );
    await waitFor(/** Second consumer receives the already-hydrated snapshot without opening extra views. */ () =>
      expect(screen.getByTestId("second")).toHaveTextContent('"domainKey":"mathematics"'),
    );
    expect(sync.listeners).toHaveLength(3);

    await act(/** Deliver an updated summary through the shared view. */ async () => {
      sync.listeners[0](
        [{ ...BASE_SUMMARY_PUBLICATION, facetSummary: { datasetId: BASE_SUMMARY_PUBLICATION.datasetId, pairs: [["health_medicine", "Health & Medicine", null, null]] } }],
        "complete",
      );
    });
    await waitFor(/** Both consumers observe the live update. */ () => {
      expect(screen.getByTestId("first")).toHaveTextContent('"domainKey":"health_medicine"');
      expect(screen.getByTestId("second")).toHaveTextContent('"domainKey":"health_medicine"');
    });

    view.rerender(
      <ZeroReadProvider>
        <Consumer label="first" enabled />
        <Consumer label="second" enabled={false} />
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

it("clears cached facet summary state on an unknown transition so late joiners and peer updates cannot see a torn snapshot", /** Verify dropping summariesView to unknown clears publications/pairs/stale marks until summariesView completes again. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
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
      sync.listeners[0]([BASE_SUMMARY_PUBLICATION], "complete");
      sync.listeners[1]({ id: true, facetsTaxonomyVersion: "v1", facetSummariesTaxonomyVersion: "v1", viewerOnlyFacetCountsReady: true }, "complete");
      sync.listeners[2](0, "complete");
    });
    await waitFor(/** First consumer receives the v1 snapshot. */ () =>
      expect(screen.getByTestId("first")).toHaveTextContent('"domainKey":"mathematics"'),
    );

    await act(/** Drop summariesView to unknown while peer views remain complete. */ async () => {
      sync.listeners[0]([BASE_SUMMARY_PUBLICATION], "unknown");
    });
    view.rerender(
      <ZeroReadProvider>
        <Consumer label="first" enabled />
        <Consumer label="late" enabled />
      </ZeroReadProvider>,
    );
    expect(screen.getByTestId("late")).toHaveTextContent("pending");

    await act(/** Advance stateView to v2 before summariesView completes again. */ async () => {
      sync.listeners[1]({ id: true, facetsTaxonomyVersion: "v2", facetSummariesTaxonomyVersion: "v2", viewerOnlyFacetCountsReady: true }, "complete");
    });
    expect(screen.getByTestId("late")).toHaveTextContent("pending");
    expect(screen.getByTestId("first")).not.toHaveTextContent('"summariesTaxonomyVersion":"v2"');

    await act(/** Re-complete summariesView with refreshed v2 summary pairs. */ async () => {
      sync.listeners[0](
        [{ ...BASE_SUMMARY_PUBLICATION, facetSummary: { datasetId: BASE_SUMMARY_PUBLICATION.datasetId, pairs: [["law_policy", "Law & Policy", null, null]] } }],
        "complete",
      );
    });
    await waitFor(/** Both consumers observe the coherent v2 snapshot. */ () => {
      expect(screen.getByTestId("first")).toHaveTextContent('"domainKey":"law_policy"');
      expect(screen.getByTestId("first")).toHaveTextContent('"summariesTaxonomyVersion":"v2"');
      expect(screen.getByTestId("late")).toHaveTextContent('"domainKey":"law_policy"');
      expect(screen.getByTestId("late")).toHaveTextContent('"summariesTaxonomyVersion":"v2"');
    });
  } finally {
    view.unmount();
  }
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
});

it("opens narrowed datasets.facetCounts only when a single-taxonomy filter is active and releases views on filter clear", /** Verify `useZeroDatasetFacetCounts` stays idle when unfiltered and queries the active `(domainKey, capabilityKey)`. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render the narrowed facet counts snapshot readout. */
  function Probe({ domainKey, capabilityKey, enabled }: { domainKey: string | null; capabilityKey: string | null; enabled: boolean }) {
    const snapshot = useZeroDatasetFacetCounts(domainKey, capabilityKey, enabled);
    return <span data-testid="counts">{snapshot === ZERO_PENDING ? "pending" : JSON.stringify(snapshot)}</span>;
  }
  const view = render(
    <ZeroReadProvider>
      <Probe domainKey={null} capabilityKey={null} enabled={false} />
    </ZeroReadProvider>,
  );
  try {
    await waitFor(/** Wait for the Zero client to mount without opening facetCounts views. */ () => expect(sync.options).toHaveLength(1));
    expect(sync.listeners).toHaveLength(0);

    view.rerender(
      <ZeroReadProvider>
        <Probe domainKey="mathematics" capabilityKey={null} enabled />
      </ZeroReadProvider>,
    );
    await waitFor(/** Opening a single-domain filter materializes facetCounts, facetState, and viewerOnlyFacetMemberCount. */ () =>
      expect(sync.listeners).toHaveLength(3),
    );
    expect(sync.queries).toContainEqual({ facetCounts: { domainKey: "mathematics", capabilityKey: null } });

    await act(/** Hydrate all three backing views for the narrowed single-domain filter. */ async () => {
      sync.listeners[0]([BASE_COUNT_PUBLICATION], "complete");
      sync.listeners[1]({ id: true, facetCountsTaxonomyVersion: "v1", viewerOnlyFacetCountsReady: true }, "complete");
      sync.listeners[2](0, "complete");
    });
    await waitFor(/** Composed counts snapshot carries taskCount, version stamp, and clean marks. */ () => {
      expect(screen.getByTestId("counts")).toHaveTextContent('"taskCount":5');
      expect(screen.getByTestId("counts")).toHaveTextContent('"countsTaxonomyVersion":"v1"');
      expect(screen.getByTestId("counts")).toHaveTextContent('"hasCountStaleMarks":false');
    });

    await act(/** Count-only stale mark surfaces hasCountStaleMarks for REST fallback. */ async () => {
      sync.listeners[0]([{ ...BASE_COUNT_PUBLICATION, countStaleMarks: [{ markId: 7, datasetId: BASE_COUNT_PUBLICATION.datasetId }] }], "complete");
    });
    await waitFor(/** Count stale mark flips hasCountStaleMarks to true. */ () =>
      expect(screen.getByTestId("counts")).toHaveTextContent('"hasCountStaleMarks":true'),
    );
  } finally {
    view.unmount();
  }
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
});

it("composes one stored word-set read per search word and answers only once every word is complete", /** Verify `useZeroDatasetSearchWords` opens one `datasets.searchWord` per word and maps each to its publication ids. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render the composed matches as word=ids pairs. */
  function Probe() {
    const matches = useZeroDatasetSearchWords(["gair", "playwright"], true);
    const text = matches instanceof Map
      ? [...matches].map(/** One word and its sorted ids. */ ([word, ids]) => `${word}=${[...ids].sort().join(",")}`).join(";")
      : matches === ZERO_PENDING ? "pending" : String(matches);
    return <span data-testid="words">{text}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(/** Wait for both word subscriptions to open. */ () => expect(sync.listeners).toHaveLength(2));
    expect(sync.queries).toEqual([{ searchWord: { word: "gair" } }, { searchWord: { word: "playwright" } }]);
    await act(/** Answer only the first word. */ async () => {
      sync.listeners[0]([{ datasetId: "a" }, { datasetId: "b" }], "complete");
    });
    expect(screen.getByTestId("words")).toHaveTextContent("pending");
    await act(/** Answer the second word with no match. */ async () => {
      sync.listeners[1]([], "complete");
    });
    await waitFor(/** Both words answered. */ () => expect(screen.getByTestId("words")).toHaveTextContent("gair=a,b;playwright="));
  } finally {
    view.unmount();
  }
});

it("reads a search past ZERO_SEARCH_WORDS words from REST, opening no word views", /** Verify an over-long search leaves `useZeroDatasetSearchWords` off, so its caller reads REST instead of opening views past the word limit. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const words = Array.from({ length: ZERO_SEARCH_WORDS + 1 }, /** One distinct word. */ (_, i) => `w${i}`);
  /** Render whether the read answered. */
  function Probe({ n }: { n: number }) {
    const matches = useZeroDatasetSearchWords(words.slice(0, n), true);
    return <span data-testid="words">{matches === undefined ? "off" : matches === ZERO_PENDING ? "pending" : "answered"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe n={ZERO_SEARCH_WORDS + 1} /></ZeroReadProvider>);
  try {
    await waitFor(/** The Zero client mounts. */ () => expect(sync.options).toHaveLength(1));
    expect(sync.listeners).toHaveLength(0);
    expect(screen.getByTestId("words")).toHaveTextContent("off");
    view.rerender(<ZeroReadProvider><Probe n={ZERO_SEARCH_WORDS} /></ZeroReadProvider>);
    await waitFor(/** At the limit, every word opens its view. */ () => expect(sync.listeners).toHaveLength(ZERO_SEARCH_WORDS));
  } finally {
    view.unmount();
  }
});

it("reads the decimal words 0-18 with both A7 forms from REST: Python 3.13 splits them into 21 words", /** The page's splitter keeps U+A7CE and U+A7CF apart, so the search passes `ZERO_SEARCH_WORDS` and opens no word view. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const words = splitSearchWords(`${Array.from({ length: 19 }, /** One decimal word. */ (_, i) => i).join(" ")} \ua7ce \ua7cf`);
  /** Render whether the read answered. */
  function Probe() {
    const matches = useZeroDatasetSearchWords(words, true);
    return <span data-testid="words">{matches === undefined ? "off" : matches === ZERO_PENDING ? "pending" : "answered"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(/** The Zero client mounts. */ () => expect(sync.options).toHaveLength(1));
    expect(words).toHaveLength(ZERO_SEARCH_WORDS + 1);
    expect(sync.listeners).toHaveLength(0);
    expect(screen.getByTestId("words")).toHaveTextContent("off");
  } finally {
    view.unmount();
  }
});
