import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { roundWire, roundsPageWire } from "@/data/custom-benchmark-rounds.test-support";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

import { CustomBenchmarkRounds } from "./custom-benchmark-rounds";

const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";
const OTHER_GROUP = "22222222-0000-4000-8000-0000000000bb";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** Renders the table over these wire rounds. */
async function renderRounds(
  items: readonly Record<string, unknown>[],
  unattributed: { group_id: string; failed_trials: number }[] = [],
) {
  const wire = roundsPageWire(items, unattributed);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(wire))),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CustomBenchmarkRounds benchmarkId={BENCHMARK_ID} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  return screen.findByRole("table", { name: "Run scores" });
}

it("marks the best complete row overall and per run group, and links each run group", async () => {
  const table = await renderRounds([
    roundWire({ score: 0.9 }),
    roundWire({ score: 0.7, group_id: OTHER_GROUP }),
    roundWire({ score: 0.4 }),
  ]);

  const rows = within(table).getAllByRole("row").slice(1);
  expect(rows[0]).toHaveTextContent("0.900 ★ best");
  expect(rows[0]).toHaveTextContent("3:00");
  expect(rows[1]).toHaveTextContent("0.700 ★");
  expect(rows[1]).not.toHaveTextContent("best");
  expect(rows[2]).not.toHaveTextContent("★");
  expect(within(rows[1] as HTMLElement).getByRole("link")).toHaveAttribute(
    "href",
    `/benchmarks/custom/${BENCHMARK_ID}?view=runs&group=${OTHER_GROUP}`,
  );
});

it("marks every complete row that ties for the best score", async () => {
  const table = await renderRounds([
    roundWire({ score: 0.7 }),
    roundWire({ score: 0.7, configuration: { ...roundWire().configuration, model_name: "other" } }),
    roundWire({ score: 0.6, group_id: OTHER_GROUP }),
  ]);

  const rows = within(table).getAllByRole("row").slice(1);
  expect(rows[0]).toHaveTextContent("0.700 ★ best");
  expect(rows[1]).toHaveTextContent("0.700 ★ best");
  expect(rows[2]).toHaveTextContent("0.600 ★");
  expect(rows[2]).not.toHaveTextContent("best");
});

it("shows an unfinished round as in progress and never marks it best", async () => {
  const table = await renderRounds([
    roundWire({ score: 1, complete: false, covered_tasks: 1 }),
  ]);

  const [row] = within(table).getAllByRole("row").slice(1);
  expect(row).toHaveTextContent("1/3 · in progress");
  expect(row).not.toHaveTextContent("★");
});

it("labels full marks and shows a dash, with coverage, for unreported values", async () => {
  const table = await renderRounds([
    roundWire({
      cost_usd: null,
      cost_covered_tasks: 0,
      cost_per_full_marks_task: null,
      reward_per_dollar: null,
      input_tokens: null,
      cache_ratio: null,
    }),
  ]);

  expect(within(table).getByRole("columnheader", { name: "Full marks" })).toBeVisible();
  const [row] = within(table).getAllByRole("row").slice(1);
  expect(row).toHaveTextContent("1/3");
  expect(row).toHaveTextContent("— · 0/3");
  expect(table).not.toHaveTextContent(/pass rate/i);
});

it("names failures that no configuration owns", async () => {
  await renderRounds([roundWire()], [{ group_id: OTHER_GROUP, failed_trials: 2 }]);

  expect(
    await screen.findByText(/2 failed trials in run group 22222222/),
  ).toBeVisible();
});

it("shows failures that never reached a round even when no row is scored yet", async () => {
  const wire = roundsPageWire([], [{ group_id: OTHER_GROUP, failed_trials: 3 }]);
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(wire))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CustomBenchmarkRounds benchmarkId={BENCHMARK_ID} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );

  expect(await screen.findByText(/3 failed trials in run group 22222222/)).toBeInTheDocument();
  expect(screen.getByText(/No scored runs yet/)).toBeInTheDocument();
});

it("re-reads when the viewer's runs change, so the first score appears", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  installFakeEventSource();
  try {
    const empty = roundsPageWire([]);
    const scored = roundsPageWire([roundWire()]);
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response(JSON.stringify(empty)))
      .mockImplementation(async () => new Response(JSON.stringify(scored)));
    vi.stubGlobal("fetch", fetchMock);
    const { Wrapper } = liveWrapper();
    render(
      <Wrapper>
        <CustomBenchmarkRounds benchmarkId={BENCHMARK_ID} devUserId="dev-contributor" />
      </Wrapper>,
    );
    await act(/** Let the stream open and acknowledge both subscriptions. */ async () => {
      await vi.advanceTimersByTimeAsync(0);
      expect(streamSubjects()).toEqual(["scores", "user_runs:dev-contributor"]);
      markReady();
    });
    expect(await screen.findByText(/No scored runs yet/)).toBeInTheDocument();

    await vi.advanceTimersByTimeAsync(120_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    emitChange(["user_runs:dev-contributor"]);

    expect(await screen.findByRole("table", { name: "Run scores" })).toBeInTheDocument();
  } finally {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});


it("uses retained token coverage when legacy task totals are incomplete", async () => {
  const table = await renderRounds([roundWire({
    input_tokens: 100, output_tokens: 10, token_covered_tasks: 1,
    retained_metrics: {
      total_trajectories: 3, observed_trajectories: 2,
      known_prompt_tokens: 250, prompt_tokens_covered_trajectories: 2,
      known_completion_tokens: 25, completion_tokens_covered_trajectories: 2,
    },
  })]);
  expect(table).toHaveTextContent("250 · partial");
  expect(table).toHaveTextContent("25 · partial");
  expect(table).not.toHaveTextContent(/trajectories/);
});

/** The rounds table in a fresh query client, as each mark row opens it. */
function roundsPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (
    <QueryClientProvider client={client}>
      <CustomBenchmarkRounds benchmarkId={BENCHMARK_ID} devUserId="dev-contributor" />
    </QueryClientProvider>
  );
  return { client, ui };
}

/** A rounds answer carrying these wire rounds. */
const answered = (items: readonly Record<string, unknown>[]) => new Response(JSON.stringify(roundsPageWire(items)));

/** How each row of the mark table is arranged: the rounds read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "rounds pending": async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => undefined)));
    render(roundsPage().ui);
    await screen.findByText("loading…");
  },
  "rounds read failed": async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 500 })));
    render(roundsPage().ui);
    await screen.findByRole("alert");
  },
  "rounds cached with a retained failure": async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(answered([roundWire()])).mockImplementation(async () => new Response("{}", { status: 500 })));
    const { client, ui } = roundsPage();
    await openWithRetainedFailure({
      ui,
      client,
      key: ["custom-benchmarks", "dev-contributor", BENCHMARK_ID, "rounds"],
      url: `/benchmarks/custom/${BENCHMARK_ID}?view=scores`,
      loaded: () => screen.findByRole("table", { name: "Run scores" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "rounds read": async () => {
    vi.stubGlobal("fetch", vi.fn(async () => answered([roundWire()])));
    render(roundsPage().ui);
    await screen.findByRole("table", { name: "Run scores" });
  },
  "no scored rounds": async () => {
    vi.stubGlobal("fetch", vi.fn(async () => answered([])));
    render(roundsPage().ui);
    await screen.findByText(/No scored runs yet/);
  },
};

it("has an arrangement for every custom-benchmark-rounds row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("custom-benchmark-rounds").map((row) => row.state).sort());
});

it.each(markCases("custom-benchmark-rounds"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/benchmarks/custom/${BENCHMARK_ID}?view=scores`);
  await MARK_STATES[state]();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
