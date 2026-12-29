import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import { fetchPersonNames, type PersonName } from "@/data/person-names-client";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { customBenchmarkSource, datasetSource } from "@/data/run-groups-client";
import { apiUrl } from "@/data/test-support";
import { runGroupKey, runGroupLineageKey } from "@/data/run-groups-hooks";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { appears } from "@/test/events";

import { createQueryClient } from "@/lib/query-client";
import { formatViewerTime } from "@/lib/utils";
import * as identityStore from "@/lib/identity-store";
import { DATASET_ID, GROUP_ID, groupWire, pageOf, renderTable } from "./run-groups.test-support";
import { RunGroupsTable } from "./run-groups-table";
import { CREDIT_REFUSAL, expectUsageLink } from "@/components/credit-refusal.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

/** The admin has set up in-app analysis and lets everyone launch it. */
function analysisLaunchable() {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal: null,
  });
}

// The names request has its own fetch-level test; here it answers from this map.
vi.mock("@/data/person-names-client", () => ({ fetchPersonNames: vi.fn() }));
// The judge picker reads the vault and catalog and has its own tests; here it hands back one judge.
vi.mock("@/components/trial-grading-retry-control", () => ({
  JudgePicker: ({ submitLabel, onSubmit }: { submitLabel: string; onSubmit: (judge: { env: Record<string, string>; judgeCredentialId?: string }) => void }) => (
    <button type="button" onClick={() => onSubmit({ env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.4" }, judgeCredentialId: "cred-1" })}>
      {submitLabel}
    </button>
  ),
}));

// A test that sets replica rows lists its groups from Zero; every other test reads REST.
const replica = vi.hoisted(() => ({ rows: undefined as { groupId: string; summary: unknown }[] | undefined }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/zero-reads")>()), useZeroRunGroupList: () => replica.rows }));

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", async (original) => ({
  ...await original<typeof import("next/navigation")>(),
  useRouter: () => ({ push }),
}));

/** Let the cache and its observers settle on the actual response. */
async function answered(client: QueryClient, key: readonly unknown[]) {
  await act(async () => {
    if (!client.getQueryState(key)?.dataUpdatedAt) {
      await new Promise<void>((resolve) => {
        const stop = client.getQueryCache().subscribe(() => {
          if (client.getQueryState(key)?.dataUpdatedAt) { stop(); resolve(); }
        });
      });
    }
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

/** Click a protected control and capture the destination after its recheck. */
async function activated(button: HTMLElement) {
  const destination = new Promise<string>((resolve) => push.mockImplementationOnce(resolve));
  await act(async () => { fireEvent.click(button); await destination; });
  return destination;
}

const UNNAMED_ID = "7b1c2f6e-0000-4000-8000-000000000001";

function namesAre(names: Readonly<Record<string, PersonName>>) {
  vi.mocked(fetchPersonNames).mockResolvedValue(new Map(Object.entries(names)));
}

beforeEach(() => {
  push.mockClear();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.mocked(fetchPersonNames).mockReset();
  namesAre({});
});

/** Builds a one-group page response with the requested total. */
function pageResponse(group: ReturnType<typeof groupWire>, total = 1) {
  return pageOf([group], total, 0);
}

afterEach(() => { vi.unstubAllGlobals(); replica.rows = undefined; });

it("says an expanded replica row's jobs are loading, then names a failed detail read", async () => {
  const summary: Record<string, unknown> = { ...groupWire({ stockout: null }) };
  delete summary.children;
  delete summary.harbor_aggregates;
  replica.rows = [{ groupId: GROUP_ID, summary: { ...summary, has_nonterminal_child: false, has_analyzable_slots: false } }];
  let answer: (response: Response) => void = () => undefined;
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => String(input) === apiUrl(`/run-groups/${GROUP_ID}`)
    ? new Promise<Response>((resolve) => { answer = resolve; })
    : Promise.resolve(new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), { status: 200, headers: { "content-type": "application/json" } }))));
  renderTable();
  const details = (await screen.findByText(GROUP_ID.slice(0, 8))).closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(await screen.findByText("Loading the group's jobs…")).toBeVisible();
  answer(new Response(JSON.stringify({ detail: "group read failed" }), { status: 500, headers: { "content-type": "application/json" } }));
  await waitFor(() => expect(screen.getAllByRole("alert").some((alert) => alert.textContent?.includes("group read failed"))).toBe(true));
  expect(screen.queryByText("Loading the group's jobs…")).toBeNull();
});

/** A group's refusal chip counts scored refusals apart from its no-answer chip. */
it("counts scored refusals beside no answers", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageOf([groupWire({
    attempts: { complete_count: 5, scored_count: 3, void_count: 1, unscored_count: 1, no_answer_count: 1, refusal_count: 2, total_count: 24 },
  })])));
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  expect(screen.getByText("1 no answer")).toBeInTheDocument();
  expect(screen.getByText("2 refusal")).toBeInTheDocument();
});

/** A withheld group's panel shows the missing-value marker in place of its attempt counts. */
it("uses the missing-value marker when trial results are withheld", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageOf([groupWire({
    trial_data_visible: false,
    attempts: { complete_count: 1, scored_count: 1, void_count: 0, unscored_count: 0, total_count: 24 },
  })])));
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  const panel = document.querySelector("[data-group-panel]");
  expect(panel).not.toBeNull();
  expect(within(panel as HTMLElement).getByText("—")).toBeInTheDocument();
  expect(screen.queryByText("1 of 24 attempts complete")).toBeNull();
  expect(screen.queryByText("1 scored")).toBeNull();
  expect(screen.queryByText("1 no answer")).toBeNull();
});

/** Expanding a withheld list row asks for no execution lineage and draws none. */
it("does not fetch or render lineage for a withheld list row", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    pageResponse(groupWire({ trial_data_visible: false })),
  );
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  await waitFor(() =>
    expect(screen.queryByText("execution lineage")).toBeNull(),
  );
  expect(
    fetchMock.mock.calls.some(([input]) => String(input).includes("/lineage?")),
  ).toBe(false);
});

/** A withheld group's running child shows no status, stage, progress or elapsed time. */
it("does not show child status, progress or elapsed time for a withheld group", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire({
    trial_data_visible: false,
    children: [{
      task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      task_name: "private task",
      job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      current_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      status: "running",
      stage: "running",
      phase: "agent",
      error: null,
    }],
    progress: {
      queued_count: 2,
      running_count: 1,
      terminal_count: 1,
      succeeded_count: 1,
      failed_count: 0,
      cancelled_count: 0,
      agent_running_count: 1,
    },
    elapsed_seconds: 3600,
  }))));
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByLabelText("Run group details withheld")).toHaveTextContent("—");
  expect(screen.queryByText("1 of 1 tasks terminal")).toBeNull();
  expect(screen.queryByText("2 queued")).toBeNull();
  expect(screen.queryByText("1 running", { exact: true })).toBeNull();
  expect(screen.queryByText("1 succeeded")).toBeNull();
  expect(screen.queryByText(/elapsed/)).toBeNull();
});

/** A withheld group in a comparison never requests that comparison's verdicts. */
it("does not fetch or show a withheld group's comparison verdicts", async () => {
  const fetchMock = vi.fn().mockResolvedValue(pageResponse(groupWire({
    trial_data_visible: false,
    comparison_id: "5b1d3c9e-8f2a-4c7b-9e1d-2a3b4c5d6e7f",
  })));
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  expect(await screen.findByText("comparison 5b1d3c9e")).toBeInTheDocument();

  expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/verdicts"))).toBe(false);
});

/** A withheld group's expansion lists no child task names, task links or run links. */
it("does not link a withheld group's children to their tasks or runs", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire({
    trial_data_visible: false,
    children: [{
      task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      task_name: "private task",
      job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      current_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      status: null,
      stage: null,
      phase: null,
      error: null,
    }],
  }))));
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByLabelText("Run group details withheld")).toBeInTheDocument();
  expect(screen.queryByText("private task")).toBeNull();
  expect(screen.queryByText("job 3990fc52")).toBeNull();
  expect(document.querySelector('a[href^="/tasks/138920ac"]')).toBeNull();
});

/** A fresh visible REST read overrides a Zero row still marked withheld, so lineage loads. */
it("uses the fresh group visibility marker when Zero's list row is stale", async () => {
  const summary: Record<string, unknown> = {
    ...groupWire({ trial_data_visible: false }),
  };
  delete summary.children;
  delete summary.harbor_aggregates;
  replica.rows = [{
    groupId: GROUP_ID,
    summary: {
      ...summary,
      has_nonterminal_child: false,
      has_analyzable_slots: false,
    },
  }];
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(new Response(JSON.stringify(groupWire({
        trial_data_visible: true,
      })), { status: 200, headers: { "content-type": "application/json" } }));
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(new Response(JSON.stringify({
        items: [], total: 0, limit: 50, next_cursor: null,
      }), { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), {
      status: 200, headers: { "content-type": "application/json" },
    }));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(await screen.findByText("No retained execution lineage.")).toBeVisible();
  expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/lineage?"))).toBe(true);
});

/** The stored row is withheld from everyone, so its submitter's values come from the API and other rows keep the dash. */
it.each([
  ["a dataset", datasetSource(DATASET_ID)],
  ["a custom benchmark", customBenchmarkSource("5d0c1e2f-0000-4000-8000-00000000c0de")],
] as const)("shows the submitter their own withheld group on %s, and nobody else's", async (_name, source) => {
  const THEIRS = "73e9790c-66c5-489b-90de-09fe18ed07fa";
  const comparison_id = "5b1d3c9e-8f2a-4c7b-9e1d-2a3b4c5d6e7f";
  /** A row as the shared store holds it once a trial behind it is closed to some reader. */
  const withheld = (overrides: Record<string, unknown>) => {
    const row: Record<string, unknown> = { ...groupWire({ trial_data_visible: false, comparison_id, ...overrides }), has_nonterminal_child: false, has_analyzable_slots: false };
    delete row.children;
    delete row.harbor_aggregates;
    return { groupId: String(row.group_id), summary: row };
  };
  replica.rows = [withheld({}), withheld({ group_id: THEIRS, submitted_by: "someone-else" })];
  const progress = { queued_count: 0, running_count: 0, terminal_count: 3, succeeded_count: 3, failed_count: 0, cancelled_count: 0 };
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes(`&group_id=${GROUP_ID}`)) return pageOf([groupWire({ comparison_id, progress })]);
    if (url.endsWith("/verdicts")) return Response.json([{
      comparison_id, group_id: GROUP_ID, baseline_group_id: "g1", measure: "reward", label: "Mean reward", verdict: "no_change",
      tasks: 19, delta: 0, ci_low: -0.1, ci_high: 0.1, mde: 0.2, wins: 1, losses: 1,
    }]);
    return pageOf([]);
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable(undefined, undefined, source);

  const mine = (await screen.findByText("3 of 3 tasks terminal")).closest("tr")!;
  expect(within(mine).getByText("complete")).toBeVisible();
  expect(within(mine).getByText("3 succeeded")).toBeVisible();
  expect(await within(mine).findByText("Mean reward: No detectable change")).toBeVisible();
  expect(within(mine).queryByLabelText("Run group details withheld")).toBeNull();
  const theirs = screen.getByText(THEIRS.slice(0, 8)).closest("tr")!;
  expect(within(theirs).getByLabelText("Run group details withheld")).toHaveTextContent("—");
  expect(within(theirs).queryByText(/tasks terminal|succeeded|Mean reward/)).toBeNull();
  const asked = fetchMock.mock.calls.map(([input]) => String(input));
  expect(asked.filter((url) => url.includes("/run-groups?"))).toHaveLength(1);
  expect(asked.some((url) => url.includes(THEIRS))).toBe(false);
});

/** Lineage shown after a visible read goes away when a later detail read fails. */
it("stops showing lineage once the fresh group read fails, whatever it said before", async () => {
  const summary: Record<string, unknown> = {
    ...groupWire({ trial_data_visible: false }),
  };
  delete summary.children;
  delete summary.harbor_aggregates;
  replica.rows = [{
    groupId: GROUP_ID,
    summary: { ...summary, has_nonterminal_child: false, has_analyzable_slots: false },
  }];
  let detailFails = false;
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(detailFails
        ? new Response(JSON.stringify({ detail: "unavailable" }), { status: 503, headers: { "content-type": "application/json" } })
        : new Response(JSON.stringify(groupWire({ trial_data_visible: true })), { status: 200, headers: { "content-type": "application/json" } }));
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(new Response(JSON.stringify({
        items: [], total: 0, limit: 50, next_cursor: null,
      }), { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), {
      status: 200, headers: { "content-type": "application/json" },
    }));
  }));
  const queryClient = renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  expect(await screen.findByText("No retained execution lineage.")).toBeVisible();

  detailFails = true;
  await queryClient.invalidateQueries({ queryKey: ["run-group"] });

  await waitFor(() => expect(screen.queryByText("No retained execution lineage.")).toBeNull());
  expect(screen.getByLabelText("Run group details withheld")).toBeInTheDocument();
});

/** A fresh REST read that withholds the group overrides a Zero row marked visible. */
it("does not render or fetch lineage when the fresh group read is withheld", async () => {
  const summary: Record<string, unknown> = {
    ...groupWire({ trial_data_visible: true }),
  };
  delete summary.children;
  delete summary.harbor_aggregates;
  replica.rows = [{
    groupId: GROUP_ID,
    summary: {
      ...summary,
      has_nonterminal_child: false,
      has_analyzable_slots: false,
    },
  }];
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(new Response(JSON.stringify(groupWire({
        trial_data_visible: false,
        children: [{
          task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
          task_name: "fresh REST detail task",
          job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
          current_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
          status: "succeeded",
          error: null,
        }],
      })), { status: 200, headers: { "content-type": "application/json" } }));
    }
    return Promise.resolve(new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), {
      status: 200, headers: { "content-type": "application/json" },
    }));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  expect(await screen.findByLabelText("Run group details withheld")).toBeVisible();

  expect(screen.queryByText("fresh REST detail task")).toBeNull();
  expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/lineage?"))).toBe(false);
});

it("names the owner with a role label and never prints the account id", async () => {
  namesAre({ "dev-admin": { name: "Ada Lovelace", role: "admin" } });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(pageOf([groupWire({ submitted_by: "dev-admin" })])),
  );
  renderTable();

  const row = (await screen.findByText("Ada Lovelace")).closest("tr")!;
  expect(within(row).getByText("admin")).toBeInTheDocument();
  expect(row).not.toHaveTextContent("dev-admin");
});

it("shows Unnamed with the role label for an owner who saved no name", async () => {
  namesAre({ [UNNAMED_ID]: { name: null, role: "contributor" } });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(pageOf([groupWire({ submitted_by: UNNAMED_ID })])),
  );
  renderTable();

  const row = (await screen.findByText("Unnamed")).closest("tr")!;
  expect(within(row).getByText("contributor")).toBeInTheDocument();
  expect(row).not.toHaveTextContent(UNNAMED_ID);
  expect(row).not.toHaveTextContent(UNNAMED_ID.slice(0, 8));
});

it("asks once for the distinct owners on the page", async () => {
  const owners = ["dev-admin", UNNAMED_ID, "dev-dev", "dev-admin"];
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageOf(
        owners.map((owner, index) =>
          groupWire({
            group_id: `${index}3e9790c-66c5-489b-90de-09fe18ed07fa`,
            submitted_by: owner,
          }),
        ),
      ),
    ),
  );
  renderTable();

  await waitFor(() => expect(screen.getAllByText("Unnamed")).toHaveLength(4));
  expect(fetchPersonNames).toHaveBeenCalledTimes(1);
  expect(vi.mocked(fetchPersonNames).mock.calls[0][0]).toEqual(
    [UNNAMED_ID, "dev-admin", "dev-dev"].sort(),
  );
});

it.each([
  ["are loading", () => new Promise<never>(() => {})],
  ["fail to load", () => Promise.reject(new Error("Names request failed with HTTP 503"))],
])("shows a placeholder and no account id while names %s", async (_state, answer) => {
  vi.mocked(fetchPersonNames).mockImplementation(answer);
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(pageOf([groupWire({ submitted_by: "dev-admin" })])),
  );
  renderTable();

  const row = (await screen.findByText("63e9790c")).closest("tr")!;
  await waitFor(() => expect(fetchPersonNames).toHaveBeenCalled());
  expect(row).not.toHaveTextContent("dev-admin");
  expect(row).not.toHaveTextContent("Unnamed");
});

it("renders partial evidence without treating provisional Harbor metrics as authoritative", async () => {
  const fingerprint = { version: "ge.comparison-fingerprint/v1", digest: `sha256:${"c".repeat(64)}` };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire({ comparison_fingerprint: fingerprint }), 51)));
  renderTable();

  expect(await screen.findByText("grok-build")).toBeInTheDocument();
  expect(screen.getByText("acme/model")).toBeInTheDocument();
  expect(screen.getByText("deerflow")).toBeInTheDocument();
  expect(screen.getByText("1 of 3 tasks terminal")).toBeInTheDocument();
  expect(screen.getByText("4 rounds · pass@4 enabled")).toBeInTheDocument();
  expect(screen.getByText("24 planned trials")).toBeInTheDocument();
  expect(screen.getByText("1 queued")).toBeInTheDocument();
  expect(screen.getByText("1 running")).toBeInTheDocument();
  expect(screen.getByText("1–1 of 51")).toBeInTheDocument();

  fireEvent.click(screen.getByText("63e9790c"));
  expect(
    screen.getByText("3 selected tasks · historical total not retained"),
  ).toBeInTheDocument();
  expect(screen.getByText("4 of 24 attempts complete")).toBeInTheDocument();
  expect(screen.getByText("2 scored")).toBeInTheDocument();
  expect(screen.getByText("1 void")).toBeInTheDocument();
  expect(screen.getByText("1 unscored")).toBeInTheDocument();
  expect(screen.getByText("2:00 elapsed")).toBeInTheDocument();
  expect(screen.getByText("$1.25 retained cost")).toBeInTheDocument();
  // An unfinished group shows no placeholder for its Harbor metrics or comparable cohort.
  expect(screen.queryByText(/Harbor metrics/)).not.toBeInTheDocument();
  expect(screen.queryByText("comparable cohort")).not.toBeInTheDocument();
  expect(screen.queryByText(/reward 0.375/)).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() =>
    expect(vi.mocked(fetch).mock.calls.at(-1)?.[0]).toContain("offset=50"),
  );
});

/** A group with unrecorded scored trials shows its outcomes with no notice under them. */
it("shows no leaderboard notice under a group's outcomes", async () => {
  // RunGroupRead.leaderboard_unrecorded, as `UnrecordedReasonCountRead.listed` orders it.
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire({
    leaderboard_unrecorded: [
      { reason: "credential_source_unknown", text: "How the run was paid for was not recorded.", count: 2 },
    ],
  }))));
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.queryByText(/Not on the leaderboard/)).toBeNull();
  expect(screen.queryByText(/was not recorded\./)).toBeNull();
});

/** A group whose scored trials all have a record shows no notice. */
it("shows no leaderboard notice for a group whose scored trials all have a record", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire())));
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByText("2 scored")).toBeInTheDocument();
  expect(screen.queryByText(/^Not on the leaderboard:/)).toBeNull();
});

it("shows a metadata line under a target for whatever the launch snapshot resolved (430)", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          targets: [
            {
              harness: "grok-build",
              model_name: "openrouter/acme/model",
              reasoning_effort: "high",
              model_provider: "openrouter",
              credential_source: "byo_api_key",
              judge: { backend: "codex", model: "gpt-5.4", effort: null },
            },
            {
              harness: "deerflow",
              model_name: "openrouter/acme/other",
              reasoning_effort: null,
              model_provider: null,
              credential_source: null,
              judge: null,
            },
          ],
        }),
        1,
      ),
    ),
  );
  renderTable();

  expect(await screen.findByText("grok-build")).toBeInTheDocument();
  expect(
    screen.getByText("effort high · API key · judge codex · gpt-5.4"),
  ).toBeInTheDocument();
  // The unlaunched target names only its harness and model -- no line invented.
  expect(screen.getByText("deerflow")).toBeInTheDocument();
  expect(screen.getByText("acme/other")).toBeInTheDocument();
});

it("hides a BYOK route prefix from target judge metadata", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          targets: [
            {
              harness: "codex",
              model_name: "gpt-5.4",
              reasoning_effort: null,
              model_provider: null,
              credential_source: null,
              judge: {
                backend: "openai/byok/anthropic/claude-haiku-5-5",
                model: "task_default",
                effort: "medium",
              },
            },
          ],
        }),
      ),
    ),
  );
  renderTable();

  expect(
    await screen.findByText("judge claude-haiku-5-5 · task_default"),
  ).toBeInTheDocument();
});

it("labels a pinned target harness@version and leaves an unpinned one bare", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          targets: [
            {
              harness: "claude-code",
              model_name: "anthropic/claude-sonnet-5",
              harness_version: "2.1.280",
            },
            { harness: "deerflow", model_name: "openrouter/acme/other" },
          ],
        }),
        1,
      ),
    ),
  );
  renderTable();

  expect(await screen.findByText("claude-code@2.1.280")).toBeInTheDocument();
  expect(screen.getByText("deerflow")).toBeInTheDocument();
});

it("tags a group launched as part of a version comparison (code review, PR 499)", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          comparison_id: "5b1d3c9e-8f2a-4c7b-9e1d-2a3b4c5d6e7f",
          targets: [
            {
              harness: "codex",
              model_name: "openai/gpt-5.4-mini",
              harness_version: "0.156.1",
            },
          ],
        }),
        1,
      ),
    ),
  );
  renderTable();

  expect(await screen.findByText("comparison 5b1d3c9e")).toHaveAttribute(
    "title",
    "Launched with the other groups tagged comparison 5b1d3c9e to compare them",
  );
});

it("names the prompts each sibling of a prompt comparison ran", async () => {
  const comparison_id = "5b1d3c9e-8f2a-4c7b-9e1d-2a3b4c5d6e7f";
  const targets = [{ harness: "codex", model_name: "openai/gpt-5.4-mini" }];
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          items: [
          groupWire({ comparison_id, targets }),
          groupWire({
            group_id: "6c2e4d0f-9a3b-4d8c-8f2e-3b4c5d6e7f80",
            comparison_id,
            targets,
            skill_overlay: {
              overlay_id: "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
              label: "tighter security prompt",
              folders: ["review-orchestrator", "review-security"],
              manifest_digest: `sha256:${"d".repeat(64)}`,
            },
          }),
          ],
          total: 2,
          limit: 50,
          offset: 0,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    ),
  );
  renderTable();

  expect(await screen.findByText("prompts: image's skills")).toBeInTheDocument();
  expect(screen.getByText("prompts: tighter security prompt")).toHaveAttribute(
    "title",
    "Uploaded skills replaced review-orchestrator, review-security in each task image",
  );
});

/** Ensure Zero comparison rows do not guess image's skills before detail confirms null. */
async function hidesComparisonFallbackBeforeDetailLoads() {
  const comparison_id = "5b1d3c9e-8f2a-4c7b-9e1d-2a3b4c5d6e7f";
  const targets = [{ harness: "codex", model_name: "openai/gpt-5.4-mini" }];
  const summary: Record<string, unknown> = {
    ...groupWire({ comparison_id, targets, skill_overlay: null }),
  };
  delete summary.children;
  delete summary.harbor_aggregates;
  delete summary.skill_overlay;
  replica.rows = [
    { groupId: GROUP_ID, summary: { ...summary, has_nonterminal_child: false, has_analyzable_slots: false } },
    {
      groupId: "6c2e4d0f-9a3b-4d8c-8f2e-3b4c5d6e7f80",
      summary: {
        ...summary,
        group_id: "6c2e4d0f-9a3b-4d8c-8f2e-3b4c5d6e7f80",
        submitted_by: "other-owner",
        has_nonterminal_child: false,
        has_analyzable_slots: false,
      },
    },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), { status: 200, headers: { "content-type": "application/json" } })),
  );
  renderTable();

  const badges = await screen.findAllByText(`comparison ${comparison_id.slice(0, 8)}`, { exact: false });
  expect(badges).toHaveLength(2);
  expect(screen.queryByText("prompts: image's skills")).toBeNull();
}

it("does not guess image's skills when a comparison overlay is withheld or un-synced", hidesComparisonFallbackBeforeDetailLoads);

/** Return a Zero detail payload when asked for GROUP_ID, otherwise an empty list. */
function detailFetchForGroup(detail: ReturnType<typeof groupWire>) {
  /** Answer `/run-groups/{id}` with *detail* and list endpoints with zero rows. */
  return function handleFetch(input: RequestInfo | URL) {
    return String(input) === apiUrl(`/run-groups/${GROUP_ID}`)
      ? Promise.resolve(
          new Response(JSON.stringify(detail), {
            status: 200,
            headers: { "content-type": "application/json" },
          }),
        )
      : Promise.resolve(
          new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), {
            status: 200,
            headers: { "content-type": "application/json" },
          }),
        );
  };
}

/** Verify an owner's expanded Zero row displays the overlay label loaded from detail. */
async function showsOwnerOverlayOnExpand() {
  const overlay = {
    overlay_id: "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
    label: "tighter security prompt",
    folders: ["review-security"],
    manifest_digest: `sha256:${"d".repeat(64)}`,
  };
  const summary: Record<string, unknown> = { ...groupWire({ stockout: null }) };
  delete summary.children;
  delete summary.harbor_aggregates;
  delete summary.skill_overlay;
  replica.rows = [
    { groupId: GROUP_ID, summary: { ...summary, has_nonterminal_child: false, has_analyzable_slots: false } },
  ];
  vi.stubGlobal("fetch", vi.fn(detailFetchForGroup(groupWire({ skill_overlay: overlay }))));
  renderTable();

  expect(await screen.findByText(GROUP_ID.slice(0, 8))).toBeInTheDocument();
  expect(screen.queryByText("prompts: tighter security prompt")).toBeNull();

  const details = screen.getByText(GROUP_ID.slice(0, 8)).closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));

  expect(await screen.findByText("prompts: tighter security prompt")).toBeInTheDocument();
}

it("shows an owner's Zero-listed prompts label once expanded detail loads", showsOwnerOverlayOnExpand);

/** Verify an owner's expanded Zero comparison row shows image's skills once null is confirmed. */
async function showsOwnerImageSkillsAfterNullDetail() {
  const comparison_id = "5b1d3c9e-8f2a-4c7b-9e1d-2a3b4c5d6e7f";
  const targets = [{ harness: "codex", model_name: "openai/gpt-5.4-mini" }];
  const summary: Record<string, unknown> = {
    ...groupWire({ comparison_id, targets, skill_overlay: null }),
  };
  delete summary.children;
  delete summary.harbor_aggregates;
  delete summary.skill_overlay;
  replica.rows = [
    { groupId: GROUP_ID, summary: { ...summary, has_nonterminal_child: false, has_analyzable_slots: false } },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(detailFetchForGroup(groupWire({ comparison_id, targets, skill_overlay: null }))),
  );
  renderTable();

  expect(await screen.findByText(`comparison ${comparison_id.slice(0, 8)}`, { exact: false })).toBeInTheDocument();
  expect(screen.queryByText("prompts: image's skills")).toBeNull();

  const details = screen.getByText(GROUP_ID.slice(0, 8)).closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));

  expect(await screen.findByText("prompts: image's skills")).toBeInTheDocument();
}

it("shows an owner's Zero-listed image's skills label once expanded detail confirms null", showsOwnerImageSkillsAfterNullDetail);

it("presents graded cohort counts with the exact visible comparison inputs", async () => {
  const taskSetDigest = `sha256:${"b".repeat(64)}`;
  const fingerprintDigest = `sha256:${"c".repeat(64)}`;
  const completed = groupWire({
    task_set_digest: taskSetDigest,
    comparison_fingerprint: {
      version: "ge.comparison-fingerprint/v1",
      digest: fingerprintDigest,
    },
    children: [
      {
        task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        status: "succeeded",
        error: null,
      },
    ],
    progress: {
      queued_count: 0,
      running_count: 0,
      terminal_count: 3,
      succeeded_count: 3,
      failed_count: 0,
      cancelled_count: 0,
    },
  });
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/cohort?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            comparison_fingerprint: {
              version: "ge.comparison-fingerprint/v1",
              digest: fingerprintDigest,
            },
            contributor_count: 2,
            run_count: 3,
            limit: 50,
            offset: 0,
            members: [],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 0,
            retryable_count: 0,
            unavailable_count: 0,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(completed));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(await screen.findByText("comparable cohort")).toBeVisible();
  expect(
    await screen.findByText("3 graded runs · 2 contributors"),
  ).toBeVisible();
  expect(screen.getByText(taskSetDigest)).toBeVisible();
  expect(screen.getByText("grok-build · acme/model")).toBeVisible();
  expect(screen.getByText("deerflow · acme/other")).toBeVisible();
  expect(screen.getByText("Harbor n_attempts = 4")).toBeVisible();
  expect(screen.getByText("ge.comparison-fingerprint/v1")).toBeVisible();
  expect(screen.getByText(fingerprintDigest)).toBeVisible();
  expect(
    screen.getByText(
      "Fingerprint also covers provider route, normalized harness parameters, judge and grader configuration, verifier and task-bundle digests, and environment capabilities.",
    ),
  ).toBeVisible();
});

it("renders a retained originating failure for the group and failed child", async () => {
  const rootError =
    "harbor exited 1: Docker daemon is not running. Please start Docker and try again.";
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          environment: "docker",
          root_error: rootError,
          children: [
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "failed",
              error: rootError,
            },
          ],
          progress: {
            queued_count: 0,
            running_count: 0,
            terminal_count: 1,
            succeeded_count: 0,
            failed_count: 1,
            cancelled_count: 0,
          },
        }),
      ),
    ),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByRole("alert", { name: "Run group failure" })).toHaveTextContent(
    rootError,
  );
  expect(screen.getByRole("alert", { name: "Child run failure" })).toHaveTextContent(
    rootError,
  );
  // No trial was indexed for the failure, so there is no build log to open.
  expect(screen.queryByRole("button", { name: "Build log" })).toBeNull();
});

/** A failed child with only a stage and reason still shows its trace. */
it("shows a child's stage and reason when no error text was stored (STA-67)", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          children: [
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "failed",
              error: null,
              failure_stage: "agent",
              failure_reason: "runner_transport",
            },
          ],
          progress: {
            queued_count: 0,
            running_count: 0,
            terminal_count: 1,
            succeeded_count: 0,
            failed_count: 1,
            cancelled_count: 0,
          },
        }),
      ),
    ),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  const heading = await screen.findByText(/agent failed · runner_transport/);
  expect(heading).toBeVisible();
  expect(heading.className).toContain("text-err");
});

it("traces a failed group to its task, stage, reason and verifier log (STA-67)", async () => {
  const rootError = "[grade] NOT SCORED: the reference fails here too";
  const trialId = "589eafc6-6cfd-4a09-9be4-0d2a4e0c2f11";
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          root_error: rootError,
          root_error_trial_id: trialId,
          root_error_task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
          children: [
            {
              task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              task_name: "acme/passes",
              job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "succeeded",
              error: null,
            },
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              task_name: "acme/fix-login",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "failed",
              error: rootError,
              failure_stage: "grader",
              failure_reason: "verifier_not_scored",
              failure_trial_id: trialId,
            },
          ],
        }),
      ),
    ),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  const groupTrace = await screen.findByRole("alert", {
    name: "Run group failure",
  });
  expect(groupTrace).toHaveTextContent(
    "acme/fix-login · grader failed · verifier_not_scored",
  );
  expect(groupTrace).toHaveTextContent(
    "The task's own reference solution fails this check in this environment",
  );
  expect(groupTrace).toHaveTextContent(rootError);
  expect(
    within(groupTrace).getByRole("button", { name: "Download verifier log" }),
  ).toBeVisible();

  const childTrace = screen.getByRole("alert", { name: "Child run failure" });
  expect(childTrace).toHaveTextContent("grader failed · verifier_not_scored");
  expect(childTrace).toHaveTextContent(rootError);
  expect(
    within(childTrace).getByRole("button", { name: "Download verifier log" }),
  ).toBeVisible();
});

it("offers the failed trial's build log under the group failure to its owner (#2281)", async () => {
  const rootError = "environment: docker buildx failed (exit 1); see image-build-environment.jsonl";
  /** The failed group as the API sends it, submitted by *submittedBy*. */
  const wire = (submittedBy: string) =>
    groupWire({
      submitted_by: submittedBy,
      root_error: rootError,
      root_error_trial_id: "589eafc6-6cfd-4a09-9be4-0d2a4e0c2f11",
      children: [
        {
          task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
          job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
          status: "failed",
          error: rootError,
        },
      ],
    });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(wire("dev-contributor"))));
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByRole("button", { name: "Build log" })).toBeVisible();
  cleanup();

  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(wire("dev-someone-else"))));
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByRole("alert", { name: "Run group failure" })).toHaveTextContent(rootError);
  expect(screen.queryByRole("button", { name: "Build log" })).toBeNull();
});

it("names the metric, in-use/limit, and waiting VMs, linked to the console quota page (428)", async () => {
  // Production-shaped: the run-group c226903d scenario from ticket 428's
  // context -- 4 vCPU per VM, project limit 32, 28 already in use.
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          quota_paced: {
            metric: "CPUS_ALL_REGIONS",
            headroom: 4,
            limit: 32,
            wave_size: 3,
            group_size: 7,
            quota_console_url:
              "https://console.cloud.google.com/iam-admin/quotas?project=ge-prod-123&metric=compute.googleapis.com%2FCPUS_ALL_REGIONS",
          },
        }),
      ),
    ),
  );
  renderTable();

  const badge = await screen.findByText(
    "quota-paced by CPUS_ALL_REGIONS (last snapshot: 28/32 in use, 4 VMs waiting); raise the quota",
  );
  expect(badge).toBeInTheDocument();
  expect(badge.closest("a")).toHaveAttribute(
    "href",
    "https://console.cloud.google.com/iam-admin/quotas?project=ge-prod-123&metric=compute.googleapis.com%2FCPUS_ALL_REGIONS",
  );
});

it("names the phase under the pooled stage chips instead of reading as the group looping (428)", async () => {
  // Production-shaped: the ticket 428 scenario -- agent VMs reached running,
  // and their trials' grader VMs are now placing, booting, and quota-paced.
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          progress: {
            queued_count: 0,
            running_count: 7,
            terminal_count: 0,
            succeeded_count: 0,
            failed_count: 0,
            cancelled_count: 0,
            booting_count: 2,
            acquiring_capacity_count: 5,
            agent_running_count: 7,
            grader_booting_count: 2,
            grader_acquiring_capacity_count: 5,
          },
        }),
      ),
    ),
  );
  renderTable();

  expect(
    await screen.findByText("agents: 7 running · graders: 2 booting, 5 acquiring capacity"),
  ).toBeInTheDocument();
  // Codex (PR 435): the primary chip counts running agent VMs, not pooled grader stages.
  expect(screen.getByText("7 running")).toBeInTheDocument();
});

it("counts graders per execution, not the pooled per-task grading count (Codex, PR 435)", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          progress: {
            queued_count: 0,
            running_count: 1,
            terminal_count: 0,
            succeeded_count: 0,
            failed_count: 0,
            cancelled_count: 0,
            grading_count: 1,
            grader_running_count: 2,
          },
        }),
      ),
    ),
  );
  renderTable();

  expect(await screen.findByText("graders: 2 grading")).toBeInTheDocument();
});

it("omits the phase line when the group carries no phase-tagged stage counts", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire())));
  renderTable();

  await screen.findByText("grok-build");
  expect(screen.queryByText(/^agents:/)).not.toBeInTheDocument();
  expect(screen.queryByText(/^graders:/)).not.toBeInTheDocument();
});

it("omits the quota-paced badge when the group has a full fit", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire())));
  renderTable();

  await screen.findByText("grok-build");
  expect(screen.queryByText(/quota-paced/)).not.toBeInTheDocument();
});

it("renders an unlinked checking-capacity badge for an inconclusive sweep", async () => {
  // fobcR/fobSv: an UNKNOWN metric is a transient read failure, never a
  // real GCP quota to name or link out to.
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          quota_paced: {
            metric: "UNKNOWN",
            headroom: 0,
            limit: 0,
            wave_size: 0,
            group_size: 50,
            quota_console_url: null,
          },
        }),
      ),
    ),
  );
  renderTable();

  const badge = await screen.findByText(
    "quota fits 0 of 50 (last snapshot; checking capacity)",
  );
  expect(badge).toBeInTheDocument();
  expect(badge.closest("a")).toBeNull();
});

it("labels a confirmed zero-wave with no metric as a physical stockout", async () => {
  // fo2lq: a confirmed-null metric with no wave at all means no candidate
  // has quota to spare — a stockout, not "0 of N" quota pressure.
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          quota_paced: {
            metric: null,
            headroom: 0,
            limit: 0,
            wave_size: 0,
            group_size: 50,
            quota_console_url: null,
          },
        }),
      ),
    ),
  );
  renderTable();

  const badge = await screen.findByText("capacity unavailable (no candidate fits one VM)");
  expect(badge).toBeInTheDocument();
  expect(badge.closest("a")).toBeNull();
});

it("renders a stock-out beside the quota pacing it coexists with", async () => {
  // 2026-09-28: the us-central1 decision was SSD-paced and stocked out; both are
  // true, and the API cannot tell a partial stock-out from a full one (PR 526).
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          quota_paced: {
            metric: "SSD_TOTAL_GB",
            headroom: 500,
            limit: 500,
            wave_size: 10,
            group_size: 17,
            quota_console_url:
              "https://console.cloud.google.com/iam-admin/quotas?project=p&metric=compute.googleapis.com%2FSSD_TOTAL_GB",
          },
          stockout: {
            machine_type: "n2-standard-4",
            region: "us-central1",
            zones: ["us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f"],
            last_seen_at: "2026-09-28T18:39:12Z",
          },
        }),
      ),
    ),
  );
  renderTable();

  const badge = await screen.findByText(
    `no n2-standard-4 stock in us-central1-a, -b, -c, -f (last seen ${formatViewerTime("2026-09-28T18:39:12Z")}); ` +
      "placing elsewhere when a region has room",
  );
  expect(badge.closest("a")).toBeNull();
  const quota = screen.getByText(/quota-paced by SSD_TOTAL_GB/);
  expect(quota.closest("a")).toHaveAttribute(
    "href",
    expect.stringContaining("metric=compute.googleapis.com%2FSSD_TOTAL_GB"),
  );
});

it("keeps the quota link when only one zone is stocked out", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          quota_paced: {
            metric: "SSD_TOTAL_GB",
            headroom: 100,
            limit: 500,
            wave_size: 2,
            group_size: 17,
            quota_console_url:
              "https://console.cloud.google.com/iam-admin/quotas?project=p&metric=compute.googleapis.com%2FSSD_TOTAL_GB",
          },
          stockout: {
            machine_type: "n2-standard-4",
            region: "us-central1",
            zones: ["us-central1-a"],
            last_seen_at: "2026-09-28T18:39:12Z",
          },
        }),
      ),
    ),
  );
  renderTable();

  expect(await screen.findByText(/no n2-standard-4 stock in us-central1-a/)).toBeVisible();
  expect(screen.getByText(/quota-paced by SSD_TOTAL_GB/).closest("a")).not.toBeNull();
});

it("shows retained execution lineage with run links and retry scheduling evidence", async () => {
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            items: [
              {
                slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                task_ordinal: 0,
                target_ordinal: 1,
                sample_ordinal: 2,
                attempt_number: 0,
                job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                predecessor_job_id: null,
                status: "failed",
                reason_code: null,
                failure_reason: "gateway_transport",
                operator_retry_reason: null,
                next_attempt_at: null,
                automatic_retry_decision: "replacement_refused",
                automatic_retry_state: "evaluated",
                automatic_retry_error: CREDIT_REFUSAL,
                automatic_retry_evaluated_at: "2026-09-01T15:00:00Z",
                is_current: false,
              },
              {
                slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                task_ordinal: 0,
                target_ordinal: 1,
                sample_ordinal: 2,
                attempt_number: 1,
                job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                predecessor_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                status: "running",
                reason_code: "rate_limit",
                failure_reason: null,
                operator_retry_reason: null,
                next_attempt_at: "2026-09-01T15:01:00Z",
                automatic_retry_decision: null,
                automatic_retry_state: "not_applicable",
                automatic_retry_error: null,
                automatic_retry_evaluated_at: null,
                is_current: true,
              },
            ],
            workbench_targets: {
              tasks: ["138920ac-ccea-4887-b7f7-d8e53cd0d2f3"],
              jobs: { "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10": "238920ac-ccea-4887-b7f7-d8e53cd0d2f3" },
            },
            total: 51,
            limit: 50,
            next_cursor: "next-lineage-page",
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(await screen.findByText("execution lineage")).toBeInTheDocument();
  expect(await screen.findByText("replaced · failed")).toBeInTheDocument();
  expect(screen.getByText("current · running")).toBeInTheDocument();
  expect(screen.getByText("rate limit")).toBeInTheDocument();
  const lineageSection = screen.getByText("execution lineage").parentElement!;
  expect(await activated(within(lineageSection).getByRole("button", { name: "job 4990fc52" }))).toBe(
    "/tasks/238920ac-ccea-4887-b7f7-d8e53cd0d2f3?job=4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
  );
  expect(await activated(within(lineageSection).getAllByRole("button", { name: "acme/fix-login" })[0])).toBe(
    "/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
  );
  expect(
    screen.getByText("automatic retry decision: replacement_refused"),
  ).toBeInTheDocument();
  expectUsageLink(screen.getByText(/^automatic retry error:/));
  expect(
    screen
      .getByText("automatic retry evaluated")
      .closest("span")
      ?.querySelector("time"),
  ).toHaveAttribute("dateTime", "2026-09-01T15:00:00Z");
  expect(
    screen.getByText("next attempt").closest("span")?.querySelector("time"),
  ).toHaveAttribute("dateTime", "2026-09-01T15:01:00Z");
  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}/lineage?limit=50`),
    { signal: expect.any(AbortSignal) },
  );
  fireEvent.click(screen.getByRole("button", { name: "Next lineage" }));
  await waitFor(() =>
    expect(String(fetchMock.mock.calls.at(-1)?.[0])).toContain(
      "cursor=next-lineage-page",
    ),
  );
  expect(
    await screen.findByText("page 2 · 51 retained executions"),
  ).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Previous lineage" }));
  expect(
    await screen.findByText("page 1 · 51 retained executions"),
  ).toBeInTheDocument();
});

it("opens a durable group target and links every compact child to its task and run", async () => {
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(
        new Response(JSON.stringify(groupWire({ workbench_targets: {
          tasks: ["138920ac-ccea-4887-b7f7-d8e53cd0d2f3"],
          jobs: { "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10": "138920ac-ccea-4887-b7f7-d8e53cd0d2f3" },
        } })), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    return Promise.resolve(
      new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  const client = renderTable(undefined, GROUP_ID);
  await answered(client, runGroupKey("dev-contributor", GROUP_ID));

  expect(await screen.findByText("3 selected tasks · historical total not retained")).toBeVisible();
  expect(screen.getByRole("link", { name: `run group ${GROUP_ID}` })).toHaveAttribute(
    "href",
    `/benchmarks/${DATASET_ID}?view=runs&group=${GROUP_ID}`,
  );
  expect(await activated(screen.getByRole("button", { name: "acme/fix-login" }))).toBe(
    "/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
  );
  expect(await activated(screen.getByRole("button", { name: "job 3990fc52" }))).toBe(
    "/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3?job=3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
  );
});

// A job whose version was deleted names no task, so no task page opens it.
it.each(["938920ac-ccea-4887-b7f7-d8e53cd0d2f3", null])("links a slot's regrade by the task its job ran: %s", async (jobTask) => {
  const slotTask = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
  const regrade = "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
  const wire = groupWire({
    workbench_targets: { tasks: [slotTask], jobs: jobTask ? { [regrade]: jobTask } : {} },
    children: [
      {
        task_id: slotTask,
        job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        current_job_id: regrade,
        current_job_task_id: jobTask,
        status: "running",
        error: null,
      },
    ],
  });
  const lineage = {
    slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    task_id: slotTask,
    task_ordinal: 0,
    target_ordinal: 0,
    sample_ordinal: 0,
    attempt_number: 1,
    job_id: regrade,
    job_task_id: jobTask,
    predecessor_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    status: "running",
    reason_code: null,
    failure_reason: null,
    operator_retry_reason: null,
    next_attempt_at: null,
    automatic_retry_decision: null,
    automatic_retry_state: "not_applicable",
    automatic_retry_error: null,
    automatic_retry_evaluated_at: null,
    is_current: true,
  };
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    const body = url.includes("/lineage?")
      ? { items: [lineage], total: 1, limit: 50, next_cursor: null, workbench_targets: { tasks: [slotTask], jobs: jobTask ? { [regrade]: jobTask } : {} } }
      : url === apiUrl(`/run-groups/${GROUP_ID}`)
        ? wire
        : { items: [], total: 0, limit: 50, offset: 0 };
    return Promise.resolve(
      new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  const client = renderTable(undefined, GROUP_ID);
  await answered(client, runGroupKey("dev-contributor", GROUP_ID));
  await answered(client, runGroupLineageKey("dev-contributor", GROUP_ID, 50, null));
  if (jobTask === null) {
    expect(screen.getAllByText(`job ${regrade}`)).toHaveLength(2);
    expect(screen.queryByRole("button", { name: /job 7990fc52/ })).not.toBeInTheDocument();
    return;
  }
  const actions = screen.getAllByRole("button", { name: "job 7990fc52" });
  expect(actions).toHaveLength(2);
  for (const action of actions) {
    expect(await activated(action)).toBe(`/tasks/${jobTask}?job=${regrade}`);
  }
});

it("links a replaced child to its current execution, and to the task when several are current", async () => {
  const replacement = "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
  const wire = groupWire({
    workbench_targets: {
      tasks: ["238920ac-ccea-4887-b7f7-d8e53cd0d2f3"],
      jobs: { [replacement]: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3" },
    },
    children: [
      {
        task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        current_job_id: replacement,
        status: "running",
        error: null,
      },
      {
        task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        current_job_id: null,
        status: "running",
        error: null,
      },
    ],
  });
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(
        new Response(JSON.stringify(wire), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    return Promise.resolve(
      new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  const client = renderTable(undefined, GROUP_ID);
  await answered(client, runGroupKey("dev-contributor", GROUP_ID));
  expect(await activated(screen.getByRole("button", { name: "job 7990fc52" }))).toBe(
    `/tasks/138920ac-ccea-4887-b7f7-d8e53cd0d2f3?job=${replacement}`,
  );
  expect(screen.queryByRole("button", { name: "job 3990fc52" })).toBeNull();
  expect(await activated(screen.getByRole("button", { name: "executions of 4990fc52" }))).toBe(
    "/tasks/238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
  );
});

it("keeps benchmark history visible when a pinned receipt target is missing", async () => {
  const missingGroupId = "73e9790c-66c5-489b-90de-09fe18ed07fa";
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    if (String(input).endsWith(`/run-groups/${missingGroupId}`)) {
      return Promise.resolve(
        new Response(JSON.stringify({ detail: "Run group not found" }), {
          status: 404,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable(undefined, missingGroupId);

  expect(await screen.findByText("grok-build")).toBeVisible();
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Run group not found",
  );
});

it("shows an exact pinned receipt even when benchmark history fails", async () => {
  const pinnedGroupId = "73e9790c-66c5-489b-90de-09fe18ed07fa";
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    if (String(input).endsWith(`/run-groups/${pinnedGroupId}`)) {
      return Promise.resolve(
        new Response(JSON.stringify(groupWire({ group_id: pinnedGroupId })), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    return Promise.resolve(
      new Response(JSON.stringify({ detail: "history unavailable" }), {
        status: 503,
        headers: { "content-type": "application/json" },
      }),
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable(undefined, pinnedGroupId);

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Run groups request failed with HTTP 503",
  );
  expect(
    await screen.findByRole("link", { name: `run group ${pinnedGroupId}` }),
  ).toBeVisible();
});

it("does not expose a pinned run group owned by another benchmark", async () => {
  const otherGroupId = "73e9790c-66c5-489b-90de-09fe18ed07fa";
  const otherDatasetId = "4ca16ac3-0000-4000-8000-000000000001";
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    if (String(input).endsWith(`/run-groups/${otherGroupId}`)) {
      return Promise.resolve(
        new Response(
          JSON.stringify(groupWire({ group_id: otherGroupId, dataset_id: otherDatasetId })),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable(undefined, otherGroupId);

  expect(await screen.findByText("grok-build")).toBeVisible();
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "does not belong to this benchmark",
  );
  expect(
    screen.queryByRole("link", { name: `run group ${otherGroupId}` }),
  ).not.toBeInTheDocument();
});

it("shows an awaiting-retry-evaluation chip sized by the retry-state's own failed-slot total", async () => {
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 2,
            retryable_count: 1,
            unavailable_count: 1,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  // 182: denominator is pending + retryable + unavailable (2+1+1=4), never
  // attempts.failedCount -- a different axis entirely.
  expect(await screen.findByText("2/4 awaiting retry evaluation")).toBeVisible();
});

it("offers a free result recovery for runs that finished on the VM (445)", async () => {
  let recovered = false;
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: recovered ? 6 : 0,
            pending_count: 0,
            retryable_count: recovered ? 0 : 6,
            unavailable_count: 0,
            recoverable_count: recovered ? 0 : 6,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (init?.method === "POST" && url.endsWith("/recover-results")) {
      recovered = true;
      return Promise.resolve(
        new Response(JSON.stringify({ group_id: GROUP_ID, recovered_job_ids: [] }), {
          status: 202,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  expect(
    await screen.findByText("6 finished on the VM; only reading the result failed"),
  ).toBeVisible();
  const listReads = () =>
    fetchMock.mock.calls.filter(([input]) => String(input).includes("/run-groups?"))
      .length;
  const listReadsBefore = listReads();
  fireEvent.click(screen.getByRole("button", { name: "Recover results (free)" }));

  await waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Recover results (free)" }),
    ).not.toBeInTheDocument(),
  );
  expect(
    fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/recover-results")),
  ).toHaveLength(1);
  // PR 441 review: recovery moves failed rows to succeeded, so the list re-reads.
  await waitFor(() => expect(listReads()).toBeGreaterThan(listReadsBefore));
});

it("retries only current typed failures and reports affected, created, and skipped counts", async () => {
  let retryAttempts = 0;
  let successfulRetries = 0;
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 0,
            retryable_count: successfulRetries > 0 ? 3 : 2,
            unavailable_count: 1,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?") && url.includes("cursor=retry-page-two")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            items: [
              {
                slot_id: "9390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                task_ordinal: 0,
                target_ordinal: 0,
                sample_ordinal: 1,
                attempt_number: 4,
                job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                predecessor_job_id: null,
                status: "failed",
                reason_code: null,
                failure_reason: "runner_transport",
                operator_retry_reason: "sandbox_startup_loss",
                next_attempt_at: null,
                automatic_retry_decision: "retry_count_exhausted",
                automatic_retry_state: "evaluated",
                automatic_retry_error: null,
                automatic_retry_evaluated_at: "2026-09-01T15:00:00Z",
                is_current: true,
              },
              ...(successfulRetries > 0
                ? [
                    {
                      slot_id: "a390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                      task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                      task_ordinal: 0,
                      target_ordinal: 0,
                      sample_ordinal: 2,
                      attempt_number: 5,
                      job_id: "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                      predecessor_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                      status: "failed",
                      reason_code: "worker_lease_loss",
                      failure_reason: "prelaunch_cleanup",
                      operator_retry_reason: "worker_lease_loss",
                      next_attempt_at: null,
                      automatic_retry_decision: "retry_count_exhausted",
                      automatic_retry_state: "evaluated",
                      automatic_retry_error: null,
                      automatic_retry_evaluated_at: "2026-09-01T15:05:00Z",
                      is_current: true,
                    },
                  ]
                : []),
            ],
            total: successfulRetries > 0 ? 4 : 3,
            limit: 2,
            next_cursor: null,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            items: [
              {
                slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                task_ordinal: 0,
                target_ordinal: 0,
                sample_ordinal: 0,
                attempt_number: 4,
                job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                predecessor_job_id: null,
                status: "failed",
                reason_code: "sandbox_startup_loss",
                failure_reason: "runner_transport",
                operator_retry_reason: "sandbox_startup_loss",
                next_attempt_at: null,
                automatic_retry_decision: "retry_count_exhausted",
                automatic_retry_state: "evaluated",
                automatic_retry_error: null,
                automatic_retry_evaluated_at: "2026-09-01T15:00:00Z",
                is_current: true,
              },
              {
                slot_id: "8390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                task_ordinal: 1,
                target_ordinal: 0,
                sample_ordinal: 0,
                attempt_number: 0,
                job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                predecessor_job_id: null,
                status: "failed",
                reason_code: "configuration_failure",
                failure_reason: "configuration_failure",
                operator_retry_reason: null,
                next_attempt_at: null,
                automatic_retry_decision: "not_retryable",
                automatic_retry_state: "evaluated",
                automatic_retry_error: null,
                automatic_retry_evaluated_at: "2026-09-01T15:00:00Z",
                is_current: true,
              },
            ],
            total: 3,
            limit: 50,
            next_cursor: "retry-page-two",
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (init?.method === "POST" && url.endsWith("/retry")) {
      retryAttempts += 1;
      if (retryAttempts === 1) {
        return Promise.reject(new Error("network response lost"));
      }
      successfulRetries += 1;
      return Promise.resolve(
        new Response(
          JSON.stringify({
            group_id: GROUP_ID,
            affected_count: 2,
            created_count: 1,
            skipped_count: 1,
            replacement_job_ids: ["5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10"],
            replayed: false,
          }),
          { status: 202, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(
      pageResponse(
        groupWire({
          children: [
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "running",
            },
          ],
          progress: {
            queued_count: 0,
            running_count: 1,
            terminal_count: 0,
            succeeded_count: 0,
            failed_count: 0,
            cancelled_count: 0,
          },
        }),
      ),
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = renderTable(undefined, GROUP_ID);
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");

  expect(
    await screen.findByText(/1 failed or cancelled runs are not retried/),
  ).toBeVisible();
  expect(
    fetchMock.mock.calls.some(([input]) =>
      String(input).includes("cursor=retry-page-two"),
    ),
  ).toBe(false);
  expect(screen.queryByRole("spinbutton")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Retry failed" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("network response lost");

  fireEvent.click(screen.getByRole("button", { name: "Retry failed" }));
  expect(await screen.findByRole("status")).toHaveTextContent(
    "2 affected · 1 created · 1 skipped",
  );
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-group", "dev-contributor", GROUP_ID],
      exact: true,
    }),
  );

  fireEvent.click(screen.getByRole("button", { name: "Retry failed" }));
  await waitFor(() =>
    expect(
      fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/retry")),
    ).toHaveLength(3),
  );
  const retryCalls = fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/retry"));
  expect(retryCalls).toHaveLength(3);
  expect(retryCalls[0]?.[1]?.body).toBe(retryCalls[1]?.[1]?.body);
  expect(JSON.parse(String(retryCalls[2]?.[1]?.body))).toMatchObject({
    max_replacements: 256,
  });
  expect(JSON.parse(String(retryCalls[2]?.[1]?.body))).not.toHaveProperty(
    "spend_ceiling_usd",
  );
  expect(JSON.parse(String(retryCalls[2]?.[1]?.body)).idempotency_key).not.toBe(
    JSON.parse(String(retryCalls[1]?.[1]?.body)).idempotency_key,
  );
  expect(JSON.parse(String(retryCalls[0]?.[1]?.body))).toMatchObject({
    reason_codes: [
      "rate_limit",
      "transient_provider_5xx",
      "sandbox_startup_loss",
      "worker_lease_loss",
      "capacity_unavailable",
      "platform_failure",
      "void_trial",
      "cancelled_trial",
    ],
    max_replacements: 256,
  });
});

it("removes retry controls after the eligible failed set is exhausted", async () => {
  let retried = false;
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 0,
            retryable_count: retried ? 0 : 1,
            unavailable_count: 0,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            items: retried
              ? []
              : [
                  {
                    slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                    task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                    task_ordinal: 0,
                    target_ordinal: 0,
                    sample_ordinal: 0,
                    attempt_number: 4,
                    job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                    predecessor_job_id: null,
                    status: "failed",
                    reason_code: "worker_lease_loss",
                    failure_reason: "prelaunch_cleanup",
                    operator_retry_reason: "worker_lease_loss",
                    next_attempt_at: null,
                    automatic_retry_decision: "retry_count_exhausted",
                    automatic_retry_state: "evaluated",
                    automatic_retry_error: null,
                    automatic_retry_evaluated_at: "2026-09-01T15:00:00Z",
                    is_current: true,
                  },
                ],
            total: retried ? 0 : 1,
            limit: 50,
            next_cursor: null,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (init?.method === "POST" && url.endsWith("/retry")) {
      retried = true;
      return Promise.resolve(
        new Response(
          JSON.stringify({
            group_id: GROUP_ID,
            affected_count: 1,
            created_count: 1,
            skipped_count: 0,
            replacement_job_ids: ["5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10"],
            replayed: false,
          }),
          { status: 202, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable(undefined, GROUP_ID);

  fireEvent.click(await screen.findByRole("button", { name: "Retry failed" }));

  expect(await screen.findByRole("status")).toHaveTextContent(
    "1 affected · 1 created · 0 skipped",
  );
  await waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Retry failed" }),
    ).not.toBeInTheDocument(),
  );
  expect(
    fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/retry")),
  ).toHaveLength(1);
});

it("replaces a cohort with its ineligibility reason or a refusal", async () => {
  const reason = "Not comparable: every run must finish with a graded result.";
  const finished = groupWire({
    comparison_fingerprint: {
      version: "ge.comparison-fingerprint/v1",
      digest: `sha256:${"c".repeat(64)}`,
    },
    children: [
      {
        task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        status: "failed",
        error: null,
      },
    ],
    progress: {
      queued_count: 0,
      running_count: 0,
      terminal_count: 1,
      succeeded_count: 0,
      failed_count: 1,
      cancelled_count: 0,
    },
  });
  let cohortStatus = 200;
  const eligibleCohort = {
    comparison_fingerprint: { version: "ge.comparison-fingerprint/v1", digest: `sha256:${"c".repeat(64)}` },
    contributor_count: 2,
    run_count: 3,
    limit: 50,
    offset: 0,
    members: [],
  };
  let cohortBody: object = eligibleCohort;
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/cohort?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify(cohortBody),
          { status: cohortStatus, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(finished));
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  renderTable(queryClient, GROUP_ID);

  expect(await screen.findByText(/3 graded runs/)).toBeVisible();
  cohortBody = { ineligible_reason: reason };
  await queryClient.invalidateQueries({ queryKey: ["run-group-cohort"] });
  const state = await screen.findByText(reason);
  expect(state).toBeVisible();
  expect(state).not.toHaveAttribute("role", "alert");
  expect(state).not.toHaveClass("text-err");
  expect(screen.queryByText(/3 graded runs/)).not.toBeInTheDocument();

  cohortBody = eligibleCohort;
  await queryClient.invalidateQueries({ queryKey: ["run-group-cohort"] });
  expect(await screen.findByText(/3 graded runs/)).toBeVisible();
  cohortStatus = 403;
  cohortBody = { detail: "access refused" };
  await queryClient.invalidateQueries({ queryKey: ["run-group-cohort"] });
  const failure = await screen.findByText("access refused");
  expect(failure).toHaveAttribute("role", "alert");
  expect(screen.queryByText(reason)).not.toBeInTheDocument();
  expect(screen.queryByText(/3 graded runs/)).not.toBeInTheDocument();

  cohortStatus = 409;
  cohortBody = { detail: reason };
  await queryClient.invalidateQueries({ queryKey: ["run-group-cohort"] });
  const legacyState = await screen.findByText(reason);
  expect(legacyState).toBeVisible();
  expect(legacyState).not.toHaveAttribute("role", "alert");
  expect(legacyState).not.toHaveClass("text-err");

  cohortStatus = 500;
  cohortBody = { detail: "database unavailable" };
  await queryClient.invalidateQueries({ queryKey: ["run-group-cohort"] });
  expect(await screen.findByText("database unavailable")).toHaveAttribute("role", "alert");
  expect(screen.queryByText(reason)).not.toBeInTheDocument();
});

it("prices the retry from the retry-state and shows each refusal in its own words", async () => {
  // Run group d9157dab: nothing was created and the panel pointed at the API log.
  const retryBodies: string[] = [];
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 0,
            retryable_count: 50,
            unavailable_count: 0,
            recoverable_count: 0,
            retryable_estimated_usd: "75.0",
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (init?.method === "POST" && url.endsWith("/retry")) {
      retryBodies.push(String(init.body));
      return Promise.resolve(
        new Response(
          JSON.stringify({
            group_id: GROUP_ID,
            affected_count: 50,
            created_count: 0,
            skipped_count: 50,
            replacement_job_ids: [],
            replayed: false,
            skipped_reasons: { refused: 50 },
            skipped_details: {
              "docker refused at retry: image(s) 'env:1' no longer live in the registry": 30,
              "retry replacement gateway route is unavailable": 20,
            },
          }),
          { status: 202, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable(undefined, GROUP_ID);

  expect(await screen.findByText(/estimated \$75\.00 for 50 runs/)).toBeInTheDocument();
  expect(screen.queryByRole("spinbutton")).toBeNull();
  expect(screen.queryByRole("button", { name: "Regrade" })).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Retry failed" }));

  const result = await screen.findByRole("alert");
  expect(result).toHaveTextContent(
    "50 affected · 0 created · 50 skipped: 50 refused by the platform",
  );
  expect(result).toHaveTextContent(
    "30 × docker refused at retry: image(s) 'env:1' no longer live in the registry",
  );
  expect(result).toHaveTextContent("20 × retry replacement gateway route is unavailable");
  expect(result).not.toHaveTextContent("API log");
  expect(JSON.parse(retryBodies[0] ?? "{}")).not.toHaveProperty("spend_ceiling_usd");
});

it.each([
  { regradable: 0, offered: false },
  { regradable: 1, offered: true },
])("names each run Regrade withholds with $regradable left to regrade", /**
 * Render a group with two runs withheld and check each status line, with and without
 * the Regrade button.
 */ async ({ regradable, offered }) => {
  vi.stubGlobal(
    "fetch",
    /** Serve the retry state, an empty lineage and the group for every other read. */
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/retry-state")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              active_count: 0,
              pending_count: 0,
              retryable_count: 2,
              unavailable_count: 0,
              recoverable_count: 0,
              retryable_estimated_usd: "0.66",
              regradable_count: regradable,
              regrade_skipped_details: { "retained source agent outcome is unavailable": 2 },
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          ),
        );
      }
      if (url.includes("/lineage?")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
            { status: 200, headers: { "content-type": "application/json" } },
          ),
        );
      }
      return Promise.resolve(pageResponse(groupWire()));
    }),
  );
  renderTable(undefined, GROUP_ID);

  const withheld = await screen.findByText("2 × retained source agent outcome is unavailable");
  expect(withheld).toHaveAttribute("role", "status");
  // The withheld lines show beside the button when some runs remain, and alone without.
  if (offered) {
    expect(screen.getByRole("button", { name: "Regrade" })).toBeInTheDocument();
  } else {
    expect(screen.queryByRole("button", { name: "Regrade" })).not.toBeInTheDocument();
  }
});

it("offers Regrade beside Retry failed with its own count, request and result", async () => {
  const retryBodies: Record<string, unknown>[] = [];
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 0,
            retryable_count: 9,
            unavailable_count: 0,
            recoverable_count: 0,
            retryable_estimated_usd: "2.97",
            regradable_count: 7,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (init?.method === "POST" && url.endsWith("/retry")) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      retryBodies.push(body);
      const regrade = body.action === "regrade";
      return Promise.resolve(
        new Response(
          JSON.stringify({
            group_id: GROUP_ID,
            affected_count: regrade ? 7 : 9,
            created_count: regrade ? 6 : 9,
            skipped_count: regrade ? 1 : 0,
            replacement_job_ids: [],
            replayed: false,
            skipped_reasons: regrade ? { refused: 1 } : {},
            skipped_details: regrade
              ? { "retained trial has no successful agent result": 1 }
              : {},
          }),
          { status: 202, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = renderTable(undefined, GROUP_ID);
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");

  expect(await screen.findByText(/estimated \$2\.97 for 9 runs/)).toBeInTheDocument();
  expect(
    screen.getByText("7 failed at grading; grades them again without running the agent"),
  ).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Regrade" }));

  const regraded = await screen.findByText(/7 affected · 6 created · 1 skipped/);
  expect(regraded).toHaveTextContent("1 × retained trial has no successful agent result");
  expect(retryBodies).toHaveLength(1);
  expect(retryBodies[0]).toMatchObject({ action: "regrade", max_replacements: 256 });
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-group-retry-state", "dev-contributor", GROUP_ID],
    }),
  );

  fireEvent.click(screen.getByRole("button", { name: "Retry failed" }));

  expect(await screen.findByText(/9 affected · 9 created · 0 skipped/)).toBeVisible();
  expect(screen.getByText(/7 affected · 6 created · 1 skipped/)).toBeVisible();
  expect(retryBodies[1]).not.toHaveProperty("action");
  expect(retryBodies[1]?.idempotency_key).not.toBe(retryBodies[0]?.idempotency_key);
});

const LATEST_ID = "5f0c3a1e-0000-4000-8000-0000000000aa";
const LATEST_BENCHMARK = "8d2e4b10-0000-4000-8000-0000000000bb";

/** The row names the newest version only when the retry state says every counted run gets it. */
it.each([
  [
    "says every run gets it",
    { regrade_on_newest: true },
    { comparison_id: "c0ffee00-0000-4000-8000-000000000001" },
    "grades them again on the newest version without running the agent",
  ],
  ["says a run does not", { regrade_on_newest: false }, {}, "grades them again without running the agent"],
  ["carries no word on it", {}, {}, "grades them again without running the agent"],
])("names the version Regrade grades when the retry state %s", async (_case, state, group, caption) => {
  /** The row's reads: this case's retry state, an empty lineage and the one group. */
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    /** A JSON response with status 200. */
    const json = (body: unknown) =>
      Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
    if (url.endsWith("/retry-state")) {
      return json({
        active_count: 0, pending_count: 0, retryable_count: 0, unavailable_count: 0,
        recoverable_count: 0, retryable_estimated_usd: "0", regradable_count: 7, ...state,
      });
    }
    if (url.includes("/lineage?")) return json({ items: [], total: 0, limit: 50, next_cursor: null });
    return Promise.resolve(pageResponse(groupWire({ dataset_id: null, custom_benchmark_id: LATEST_BENCHMARK, ...group })));
  }));
  renderTable(undefined, GROUP_ID);

  expect(await screen.findByText(`7 failed at grading; ${caption}`)).toBeInTheDocument();
});

/** A custom-benchmark group's fetches with *newer* failed tasks on a newer version; each
 *  rerun body is kept, and a rerun answers with the new group. */
function latestFetch(newer: number, rerunBodies: Record<string, unknown>[]) {
  return vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const json = (body: unknown, status = 200) =>
      Promise.resolve(
        new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }),
      );
    if (url.endsWith("/retry-state")) {
      return json({
        active_count: 0,
        pending_count: 0,
        retryable_count: 1,
        unavailable_count: 0,
        newer_version_task_ids: Array.from({ length: newer }, (_, i) => `${LATEST_ID.slice(0, -2)}${i}0`),
      });
    }
    if (url.includes("/lineage?")) return json({ items: [], total: 0, limit: 50, next_cursor: null });
    if (init?.method === "POST" && url.endsWith("/rerun")) {
      rerunBodies.push(JSON.parse(String(init.body)) as Record<string, unknown>);
      return json(groupWire({ group_id: LATEST_ID, dataset_id: null, custom_benchmark_id: LATEST_BENCHMARK }), 202);
    }
    return Promise.resolve(
      pageResponse(groupWire({ dataset_id: null, custom_benchmark_id: LATEST_BENCHMARK })),
    );
  });
}

it("offers Use latest version for failed tasks with a newer version and links the new run", async () => {
  const rerunBodies: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", latestFetch(2, rerunBodies));
  const queryClient = renderTable(undefined, GROUP_ID, customBenchmarkSource(LATEST_BENCHMARK));
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");

  expect(
    await screen.findByText(
      "2 failed tasks have a newer version in the benchmark; runs them as a new run on that version",
    ),
  ).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Use latest version" }));

  const started = await screen.findByRole("status", { name: "Use latest version result" });
  expect(started).toHaveTextContent("Started a new run on the latest versions.");
  expect(within(started).getByRole("link", { name: "Open the new run" })).toHaveAttribute(
    "href",
    `/benchmarks/custom/${LATEST_BENCHMARK}?view=runs&group=${LATEST_ID}`,
  );
  expect(rerunBodies).toHaveLength(1);
  expect(rerunBodies[0]).toMatchObject({ scope: "newer_versions" });
  expect(rerunBodies[0]?.idempotency_key).toEqual(expect.any(String));
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-group-retry-state", "dev-contributor", GROUP_ID],
    }),
  );
});

it("resends Use latest version under its key for the same tasks, and a fresh key once others moved", async () => {
  const keys: unknown[] = [];
  let newer = ["task-a"];
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const json = (body: unknown, status = 200) =>
        Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));
      if (url.endsWith("/retry-state")) {
        return json({ active_count: 0, pending_count: 0, retryable_count: 1, unavailable_count: 0, newer_version_task_ids: newer });
      }
      if (url.includes("/lineage?")) return json({ items: [], total: 0, limit: 50, next_cursor: null });
      if (init?.method === "POST" && url.endsWith("/rerun")) {
        keys.push((JSON.parse(String(init.body)) as Record<string, unknown>).idempotency_key);
        // The first two answers are lost: the run may have been stored, so the key is kept.
        return keys.length <= 2 ? json({ detail: "gateway timeout" }, 504) : json(groupWire({ group_id: LATEST_ID }), 202);
      }
      return Promise.resolve(pageResponse(groupWire({ dataset_id: null, custom_benchmark_id: LATEST_BENCHMARK })));
    }),
  );
  const queryClient = renderTable(undefined, GROUP_ID, customBenchmarkSource(LATEST_BENCHMARK));
  const press = () => fireEvent.click(screen.getByRole("button", { name: "Use latest version" }));

  await screen.findByRole("button", { name: "Use latest version" });
  press();
  await waitFor(() => expect(keys).toHaveLength(1));
  await waitFor(() => expect(screen.getByRole("button", { name: "Use latest version" })).toBeEnabled());
  press();
  await waitFor(() => expect(keys).toHaveLength(2));
  // Another task's fix moves it; the run is offered again with a different newer task.
  newer = ["task-b"];
  await queryClient.invalidateQueries({ queryKey: ["run-group-retry-state", "dev-contributor", GROUP_ID] });
  await waitFor(() => expect(screen.getByRole("button", { name: "Use latest version" })).toBeEnabled());
  press();
  await waitFor(() => expect(keys).toHaveLength(3));

  expect(keys[1]).toBe(keys[0]);
  expect(keys[2]).not.toBe(keys[0]);
});

it("offers no Use latest version when no failed task has a newer version", async () => {
  vi.stubGlobal("fetch", latestFetch(0, []));
  renderTable(undefined, GROUP_ID, customBenchmarkSource(LATEST_BENCHMARK));

  expect(await screen.findByRole("button", { name: "Retry failed" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Use latest version" })).toBeNull();
});

it("rounds a retry estimate up to the next cent, never down", async () => {
  // Review 3: "1.000000000001" became "1.00", below what the API then required.
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 0,
            retryable_count: 1,
            unavailable_count: 0,
            recoverable_count: 0,
            retryable_estimated_usd: "1.000000000001",
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable(undefined, GROUP_ID);

  expect(await screen.findByText(/estimated \$1\.01 for 1 runs/)).toBeInTheDocument();
});

it("exposes retained Harbor metrics only for a terminal group", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          total_task_count: 3,
          children: [
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              task_name: "acme/fix-login",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "succeeded",
            },
            {
              task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              task_name: "acme/add-cache",
              job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "failed",
            },
            {
              task_id: "338920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              task_name: "acme/parse-csv",
              job_id: "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "cancelled",
            },
          ],
          progress: {
            queued_count: 0,
            running_count: 0,
            terminal_count: 3,
            succeeded_count: 1,
            failed_count: 1,
            cancelled_count: 1,
          },
          harbor_aggregates: [
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              eval_name: "grok-build__benchmark",
              metrics: [{ reward: 0.375, accuracy: 0.5 }],
              pass_at_k: { "1": 0.625, "4": 0.875 },
            },
            {
              task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              eval_name: "deerflow__benchmark",
              metrics: [{ reward: 0.25 }],
              pass_at_k: { "4": 0.5 },
            },
          ],
        }),
      ),
    ),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  expect(screen.getByText("3 of 3 selected tasks")).toBeInTheDocument();
  expect(screen.getByText("reward 0.375")).toBeInTheDocument();
  expect(screen.getByText("accuracy 0.5")).toBeInTheDocument();
  expect(screen.getByText("pass@1 0.625")).toBeInTheDocument();
  expect(screen.getByText("pass@4 0.875")).toBeInTheDocument();
  expect(
    screen.getByLabelText(
      "Harbor aggregate for acme/fix-login, eval grok-build__benchmark, job 3990fc52",
    ),
  ).toBeInTheDocument();
  expect(
    screen.getByLabelText(
      "Harbor aggregate for acme/add-cache, eval deerflow__benchmark, job 4990fc52",
    ),
  ).toBeInTheDocument();
  expect(screen.getByText("reward 0.25")).toBeInTheDocument();
  expect(screen.getByText("pass@4 0.5")).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Cancel group" }),
  ).not.toBeInTheDocument();
});

it("cancels a nonterminal group, disables the action, and refreshes group state", async () => {
  let resolveCancellation!: (response: Response) => void;
  const cancellation = new Promise<Response>((resolve) => {
    resolveCancellation = resolve;
  });
  const fetchMock = vi.fn((_: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return cancellation;
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = renderTable();
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");

  fireEvent.click(await screen.findByText("63e9790c"));
  const cancel = screen.getByRole("button", { name: "Cancel group" });
  fireEvent.click(cancel);

  expect(
    await screen.findByRole("button", { name: "Cancelling…" }),
  ).toBeDisabled();
  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}/cancel`),
    { method: "POST" },
  );

  resolveCancellation(
    new Response(JSON.stringify(groupWire()), {
      status: 202,
      headers: { "content-type": "application/json" },
    }),
  );
  await waitFor(() => {
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-group", "dev-contributor", GROUP_ID],
      exact: true,
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-groups", "dev-contributor", DATASET_ID],
    });
  });
});

it("pauses a nonterminal group through its pause route and refreshes group state", async () => {
  const fetchMock = vi.fn((_: RequestInfo | URL, init?: RequestInit) =>
    Promise.resolve(
      init?.method === "POST"
        ? new Response(JSON.stringify(groupWire({ paused_at: "2026-11-03T16:00:00Z" })), {
            status: 200,
            headers: { "content-type": "application/json" },
          })
        : pageResponse(groupWire()),
    ),
  );
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = renderTable();
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");

  fireEvent.click(await screen.findByText("63e9790c"));
  fireEvent.click(screen.getByRole("button", { name: "Pause group" }));

  await waitFor(() => {
    expect(fetchMock).toHaveBeenCalledWith(apiUrl(`/run-groups/${GROUP_ID}/pause`), {
      method: "POST",
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-group", "dev-contributor", GROUP_ID],
      exact: true,
    });
  });
});

it("says a paused group's queued trials wait, and offers Resume beside Cancel", async () => {
  const fetchMock = vi.fn((_: RequestInfo | URL, init?: RequestInit) =>
    Promise.resolve(
      init?.method === "POST"
        ? new Response(JSON.stringify(groupWire()), {
            status: 200,
            headers: { "content-type": "application/json" },
          })
        : pageResponse(
            groupWire({
              paused_at: "2026-11-03T16:00:00Z",
              progress: { ...groupWire().progress, queued_count: 2, running_count: 1 },
            }),
          ),
    ),
  );
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  expect(await screen.findByText("paused")).toBeInTheDocument();
  fireEvent.click(screen.getByText("63e9790c"));

  expect(screen.getByRole("status", { name: "Pause" })).toHaveTextContent(
    "paused — 2 queued trials wait; 1 running trial finishing and grading",
  );
  expect(screen.queryByRole("button", { name: "Pause group" })).toBeNull();
  expect(screen.getByRole("button", { name: "Cancel group" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Resume group" }));

  await waitFor(() =>
    expect(fetchMock).toHaveBeenCalledWith(apiUrl(`/run-groups/${GROUP_ID}/resume`), {
      method: "POST",
    }),
  );
});

it("labels a paused group paused while only running trials are left", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          paused_at: "2026-11-03T16:00:00Z",
          progress: { ...groupWire().progress, queued_count: 0, running_count: 1 },
        }),
      ),
    ),
  );
  renderTable();

  // The summary chip; the child row keeps its own "running" status.
  expect(await screen.findByText("paused")).toBeInTheDocument();
});

it("labels a paused group paused while only automatic retries remain", async () => {
  const failedChildren = groupWire().children.map((child) => ({ ...child, status: "failed" }));
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          paused_at: "2026-11-03T16:00:00Z",
          children: failedChildren,
          progress: { ...groupWire().progress, queued_count: 0, running_count: 0, failed_count: 2 },
        }),
      ),
    ),
  );
  renderTable();

  // The summary chip; each child row keeps its own "failed" status.
  expect(await screen.findByText("paused")).toBeInTheDocument();
});

it("disables Cancel while a Pause request is in flight", async () => {
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/pause")) return new Promise<Response>(() => {});
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ active_count: 0, pending_count: 0, retryable_count: 0, unavailable_count: 0 }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  fireEvent.click(await screen.findByRole("button", { name: "Pause group" }));

  expect(await screen.findByRole("button", { name: "Pausing…" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Cancel group" })).toBeDisabled();
});

it("offers Pause and Cancel while only automatic retries remain", async () => {
  const failedChildren = groupWire().children.map((child) => ({ ...child, status: "failed" }));
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            active_count: 0,
            pending_count: 2,
            retryable_count: 0,
            unavailable_count: 0,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    return Promise.resolve(pageResponse(groupWire({ children: failedChildren })));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  // Every child failed, but the scheduler may still create replacement trials.
  expect(await screen.findByRole("button", { name: "Pause group" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Cancel group" })).toBeVisible();
});

it("retries a cancelled group's stopped trials under its own label and reason", async () => {
  /** A JSON response with the given status. */
  const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json" },
    });
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(
        json({
          active_count: 0,
          pending_count: 0,
          retryable_count: 2,
          unavailable_count: 0,
          retryable_estimated_usd: "1.50",
        }),
      );
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(json({ items: [], total: 0, limit: 50, next_cursor: null }));
    }
    if (init?.method === "POST" && url.endsWith("/retry")) {
      return Promise.resolve(
        json(
          {
            group_id: GROUP_ID,
            affected_count: 2,
            created_count: 2,
            skipped_count: 0,
            replacement_job_ids: [],
            replayed: false,
          },
          202,
        ),
      );
    }
    return Promise.resolve(
      pageResponse(groupWire({ cancel_requested_at: "2026-11-03T16:00:00Z" })),
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  fireEvent.click(await screen.findByRole("button", { name: "Retry cancelled group" }));

  expect(screen.getByText(/estimated \$1\.50 for 2 runs; reopens the group/)).toBeVisible();
  await waitFor(() => {
    const retry = fetchMock.mock.calls.find(
      ([input, init]) => init?.method === "POST" && String(input).endsWith("/retry"),
    );
    expect(JSON.parse(String(retry?.[1]?.body)).reason_codes).toContain("cancelled_trial");
  });
});

it("says a cancelled group's launched trials are finishing, and offers no second cancel", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          cancel_requested_at: "2026-09-30T16:00:00Z",
          progress: { ...groupWire().progress, running_count: 1 },
        }),
      ),
    ),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByRole("status", { name: "Cancellation" })).toHaveTextContent(
    "cancelling — queued trials stopped; 1 running trial finishing and grading",
  );
  expect(screen.queryByRole("button", { name: "Cancel group" })).toBeNull();
});

it("says a cancelled group finished once no trial is left running", async () => {
  const done = groupWire({ cancel_requested_at: "2026-09-30T16:00:00Z" });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse({
        ...done,
        children: done.children.map((child) => ({ ...child, status: "succeeded" })),
        progress: { ...done.progress, running_count: 0 },
      }),
    ),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.getByRole("status", { name: "Cancellation" })).toHaveTextContent(
    "cancelled — queued trials stopped; launched trials finished and graded",
  );
});

it("states the concurrency cap in task units next to the trial cap (Codex, PR 433)", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          max_concurrency: 2,
          selected_task_count: 3,
          planned_trial_count: 6,
          progress: {
            queued_count: 2,
            running_count: 1,
            terminal_count: 0,
            succeeded_count: 0,
            failed_count: 0,
            cancelled_count: 0,
          },
        }),
      ),
    ),
  );
  renderTable();

  expect(
    await screen.findByText("1 of 3 tasks running · at most 2 trials at once"),
  ).toBeInTheDocument();
});

/** A table whose one group has *children* statuses and *pending* retries awaiting a decision. */
function analyzableGroup(statuses: readonly string[], pending: number) {
  const base = groupWire();
  const group = groupWire({
    children: base.children.map((child, index) => ({ ...child, status: statuses[index] })),
  });
  const json = (body: unknown) =>
    Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/lineage?")) return json({ items: [], total: 0, limit: 50, next_cursor: null });
      if (url.endsWith("/retry-state")) {
        return json({ active_count: 0, pending_count: pending, retryable_count: 0, unavailable_count: 0 });
      }
      if (url.includes("/analyses")) return json([]);
      return Promise.resolve(pageResponse(group));
    }),
  );
}

// R4: a group is analyzed over what it has, so runs still going or awaiting a retry
// no longer hold Analyze back; failures are what the analysis is for.
it.each([
  ["a finished group", ["succeeded", "failed", "succeeded"], 0, true],
  ["a group with a run still going", ["succeeded", "running", "succeeded"], 0, true],
  ["a group whose failures await automatic retries (Codex, PR 819)", ["succeeded", "failed", "succeeded"], 1, true],
])("enables Analyze on an opened row for %s", async (_name, statuses, pending, offered) => {
  analysisLaunchable();
  namesAre({});
  analyzableGroup(statuses, pending);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  await screen.findByText("execution lineage");
  if (pending > 0) await screen.findByText(/await automatic retry exhaustion/);

  const analyze = await screen.findByRole("button", { name: "SE analyze" });
  if (offered) expect(analyze).toBeEnabled();
  else expect(analyze).toBeDisabled();
});

it("offers no Analyze on an opened group whose every slot was cancelled before it ran", async () => {
  analysisLaunchable();
  namesAre({});
  const base = groupWire();
  const cancelled = groupWire({
    children: base.children.map((child) => ({ ...child, status: "cancelled" })),
    progress: { queued_count: 0, running_count: 0, terminal_count: 3, succeeded_count: 0, failed_count: 0, cancelled_count: 3 },
    attempts: { complete_count: 0, scored_count: 0, void_count: 0, unscored_count: 0, total_count: 3 },
  });
  const json = (body: unknown) =>
    Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/lineage?")) return json({ items: [], total: 0, limit: 50, next_cursor: null });
      if (url.endsWith("/retry-state")) return json({ active_count: 0, pending_count: 0, retryable_count: 0, unavailable_count: 0 });
      if (url.includes("/analyses")) return json([]);
      return Promise.resolve(pageResponse(cancelled));
    }),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  await screen.findByText("execution lineage");
  // The control loads its launch options asynchronously, so wait long enough for it to have appeared.
  await expect(screen.findByRole("button", { name: "SE analyze" }, { timeout: 500 })).rejects.toThrow();
});

it("runs a finished group again under one key, and offers no Run again while it runs", async () => {
  const finished = groupWire();
  const done = {
    ...finished,
    children: finished.children.map((child) => ({ ...child, status: "succeeded" })),
    progress: { ...finished.progress, queued_count: 0, running_count: 0 },
  };
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/retry-state")) return Promise.resolve(Response.json({ can_run_again: true, active_count: 0, pending_count: 0, retryable_count: 0, unavailable_count: 0 }));
    if (init?.method === "POST") {
      return Promise.resolve(
        new Response(JSON.stringify({ ...done, group_id: UNNAMED_ID }), {
          status: 202,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    return Promise.resolve(pageResponse(done));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  await waitFor(() => expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run again" }));

  expect(await screen.findByRole("status")).toHaveTextContent("Started a new run");
  const [url, init] = fetchMock.mock.calls.find(([, call]) => call?.method === "POST")!;
  expect(url).toBe(apiUrl(`/run-groups/${GROUP_ID}/rerun`));
  expect(JSON.parse(String(init!.body))).toEqual({
    idempotency_key: expect.stringMatching(new RegExp(`^rerun:${GROUP_ID}:`)),
  });
});

it("marks a custom benchmark's run scores stale after a rerun from its Runs list", async () => {
  const finished = groupWire();
  const done = {
    ...finished,
    children: finished.children.map((child) => ({ ...child, status: "succeeded" })),
    progress: { ...finished.progress, queued_count: 0, running_count: 0 },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) =>
      Promise.resolve(
        String(input).endsWith("/retry-state") ? Response.json({ can_run_again: true, active_count: 0, pending_count: 0, retryable_count: 0, unavailable_count: 0 }) : init?.method === "POST"
          ? new Response(JSON.stringify({ ...done, group_id: UNNAMED_ID }), {
              status: 202,
              headers: { "content-type": "application/json" },
            })
          : pageResponse(done),
      ),
    ),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const roundsKey = customBenchmarkKeys.rounds("dev-contributor", DATASET_ID);
  client.setQueryData(roundsKey, []);
  renderTable(client, undefined, customBenchmarkSource(DATASET_ID));

  fireEvent.click(await screen.findByText("63e9790c"));
  await waitFor(() => expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run again" }));

  expect(await screen.findByRole("status")).toHaveTextContent("Started a new run");
  expect(client.getQueryState(roundsKey)?.isInvalidated).toBe(true);
});

it("says a comparison sibling's Run again reruns the whole comparison", async () => {
  const finished = groupWire();
  const sibling = {
    ...finished,
    comparison_id: "c0ffee00-0000-4000-8000-000000000001",
    children: finished.children.map((child) => ({ ...child, status: "succeeded" })),
    progress: { ...finished.progress, queued_count: 0, running_count: 0 },
  };
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) =>
    Promise.resolve(
      String(input).endsWith("/retry-state") ? Response.json({ can_run_again: true, active_count: 0, pending_count: 0, retryable_count: 0, unavailable_count: 0 }) : init?.method === "POST"
        ? new Response(JSON.stringify({ ...sibling, group_id: UNNAMED_ID }), {
            status: 202,
            headers: { "content-type": "application/json" },
          })
        : pageResponse(sibling),
    ),
  );
  vi.stubGlobal("fetch", fetchMock);
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  const button = screen.getByRole("button", { name: "Run comparison again" });
  await waitFor(() => expect(button).toBeEnabled());
  expect(button).toHaveAttribute("title", expect.stringContaining("every version"));
  fireEvent.click(button);

  expect(await screen.findByRole("status")).toHaveTextContent(
    "Started the whole comparison again",
  );
  const [, init] = fetchMock.mock.calls.find(([, call]) => call?.method === "POST")!;
  expect(JSON.parse(String(init!.body))).toEqual({
    idempotency_key: expect.stringMatching(/^rerun:c0ffee00-0000-4000-8000-000000000001:/),
  });
});

it("offers no Run again while a group still has a task running", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire())));
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  expect(screen.queryByRole("button", { name: "Run again" })).toBeNull();
});


it("shows a group's known partial recorded cost when no estimate is available", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire({ cost_usd: null, retained_metrics: { total_trajectories: 8, observed_trajectories: 8, known_cost_usd: 0.25, cost_usd_covered_trajectories: 6 } }))));
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  expect(screen.getByText("$0.2500 recorded · partial")).toBeVisible();
});


it.each([["contributor", false], ["admin", false], ["contributor", true], ["admin", true]] as const)("gates shared group mutation controls for %s running=%s", async (role, running) => {
  identityStore.setIdentity(identityStore.PRESETS[role]);
  const group = groupWire({ submitted_by: "foreign-owner", children: groupWire().children.map((child) => ({ ...child, status: running ? "running" : "failed" })) });
  const json = (body: unknown) => Promise.resolve(Response.json(body));
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) return json({ items: [{
      slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10", task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      task_ordinal: 0, target_ordinal: 0, sample_ordinal: 0, attempt_number: 0,
      job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", predecessor_job_id: null,
      status: "failed", reason_code: null, failure_reason: null, operator_retry_reason: null,
      next_attempt_at: null, automatic_retry_decision: null, automatic_retry_state: "not_applicable",
      automatic_retry_error: null, automatic_retry_evaluated_at: null, is_current: true,
    }], total: 1, limit: 50, next_cursor: null });
    if (url.endsWith("/retry-state")) return role === "admin" ? json({ active_count: 0, pending_count: 0, retryable_count: 1, unavailable_count: 0, regradable_count: 1, recoverable_count: 1 }) : Promise.resolve(Response.json({ detail: "not found" }, { status: 404 }));
    if (url.includes("/analyses")) return json([]);
    return Promise.resolve(pageResponse(group));
  });
  vi.stubGlobal("fetch", fetchMock);
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  await screen.findByText("execution lineage");
  expect(await screen.findByText("current · failed")).toBeVisible();
  const requestedRetryState = () => fetchMock.mock.calls.some(([input]) => String(input).endsWith("/retry-state"));
  if (role === "admin") {
    await waitFor(() => expect(screen.getByText(/finished on the VM/)).toBeInTheDocument());
    expect(requestedRetryState()).toBe(true);
  } else {
    expect(requestedRetryState()).toBe(false);
    expect(screen.queryByText(/retry state request failed/i)).not.toBeInTheDocument();
  }
  for (const name of [...(running ? ["Cancel group"] : [/Run again/]), "Recover results (free)", "Retry failed", "Regrade"]) {
    if (role === "admin") expect(screen.getByRole("button", { name })).toBeInTheDocument();
    else expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  }
});


it.each([["contributor", false], ["admin", false], ["contributor", true], ["admin", true]] as const)("preserves owned lifecycle after execution downgrade: %s running=%s", async (role, running) => {
  identityStore.setIdentity(identityStore.PRESETS[role]);
  const canRunAgain = role === "admin";
  const group = groupWire({ children: groupWire().children.map((child) => ({ ...child, status: running ? "running" : "failed" })) });
  const json = (body: unknown) => Promise.resolve(Response.json(body));
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) return json({ items: [], total: 0, limit: 50, next_cursor: null });
    if (url.endsWith("/retry-state")) return json({ can_run_again: canRunAgain, active_count: 0, pending_count: 0, retryable_count: canRunAgain ? 1 : 0, unavailable_count: canRunAgain ? 0 : 1, regradable_count: 1, recoverable_count: 1 });
    if (url.includes("/analyses")) return json([]);
    return Promise.resolve(pageResponse(group));
  }));
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  expect(await screen.findByRole("button", { name: "Recover results (free)" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Regrade" })).toBeEnabled();
  if (running) expect(screen.getByRole("button", { name: "Cancel group" })).toBeEnabled();
  else if (canRunAgain) expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled();
  else expect(screen.getByRole("button", { name: "Run again" })).toBeDisabled();
  if (canRunAgain) expect(screen.getByRole("button", { name: "Retry failed" })).toBeEnabled();
  else expect(screen.queryByRole("button", { name: "Retry failed" })).not.toBeInTheDocument();
});

/** One retained execution as the lineage route writes it. */
const lineageItem = {
    slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    task_ordinal: 0,
    target_ordinal: 0,
    sample_ordinal: 0,
    attempt_number: 0,
    job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    predecessor_job_id: null,
    status: "pending",
    reason_code: null,
    failure_reason: null,
    operator_retry_reason: null,
    next_attempt_at: null,
    automatic_retry_decision: null,
    automatic_retry_state: "not_applicable",
    automatic_retry_error: null,
    automatic_retry_evaluated_at: null,
    is_current: true,
};
const groupWorkbenchTargets = {
  tasks: [lineageItem.task_id, groupWire().children[1].task_id],
  jobs: { [lineageItem.job_id]: lineageItem.task_id },
};

/** Wait for the group list before expanding the row the viewer selected. */
async function expandGroup() {
  const summary = await appears(() => screen.queryByText(GROUP_ID.slice(0, 8)));
  fireEvent.click(summary);
}

it.each([true, false])("labels an unnamed task with or without a workbench target (%s)", async (authorized) => {
  const wire = groupWire({ children: [{ ...groupWire().children[0], task_name: null }] });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (String(input) === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Response.json(authorized ? { ...wire, workbench_targets: groupWorkbenchTargets } : wire);
    }
    return pageResponse(wire);
  }));
  const client = renderTable();
  await expandGroup();
  await answered(client, runGroupKey("dev-contributor", GROUP_ID));

  const jobs = within(screen.getByRole("region", { name: /Jobs in group/ }));
  expect(jobs.getByText("task 138920ac")).toBeVisible();
  expect(jobs.queryByRole("link", { name: "task 138920ac" })).toBeNull();
  if (authorized) {
    expect(await activated(jobs.getByRole("button", { name: "task 138920ac" }))).toBe(`/tasks/${lineageItem.task_id}`);
  } else {
    expect(jobs.queryByRole("button", { name: "task 138920ac" })).toBeNull();
  }
});

/** A group's job list and lineage keep their independently authorized controls inside the viewports. */
it("keeps a group's jobs and its execution lineage in four-row scroll viewports", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === apiUrl(`/run-groups/${GROUP_ID}`)) return Response.json(groupWire({ workbench_targets: groupWorkbenchTargets }));
    if (path.includes("/lineage?")) return Response.json({ items: [lineageItem], total: 1, limit: 50, next_cursor: null, workbench_targets: groupWorkbenchTargets });
    return pageResponse(groupWire());
  }));
  renderTable();
  await expandGroup();

  const jobs = within(await appears(() => screen.queryByRole("region", { name: /Jobs in group/ })));
  const task = await appears(() => jobs.queryByRole("button", { name: "acme/add-cache" }));
  expect(await activated(task)).toBe(`/tasks/${groupWire().children[1].task_id}`);
  const lineage = within(await appears(() => screen.queryByRole("region", { name: /Execution lineage of group/ })));
  expect(lineage.getByText("current · pending")).toBeInTheDocument();
  const job = lineage.getByRole("button", { name: "job 3990fc52" });
  expect(await activated(job)).toBe(`/tasks/${lineageItem.task_id}?job=${lineageItem.job_id}`);
});

it.each(["detail", "lineage"] as const)("retires a revoked %s action until the target returns, retaining execution evidence", async (scope) => {
  const pending = Promise.withResolvers<Response>();
  const started = Promise.withResolvers<void>();
  let invalidate = false;
  const wire = groupWire();
  const lineage = { items: [lineageItem], total: 1, limit: 50, next_cursor: null };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    const source = path === apiUrl(`/run-groups/${GROUP_ID}`) ? "detail" : path.includes("/lineage?") ? "lineage" : null;
    if (!source) return pageResponse(wire);
    if (invalidate && source === scope) {
      started.resolve();
      return pending.promise;
    }
    return Response.json({ ...(source === "detail" ? wire : lineage), workbench_targets: groupWorkbenchTargets });
  }));
  const client = renderTable();
  await expandGroup();
  const region = within(await appears(() => screen.queryByRole("region", {
    name: scope === "detail" ? /Jobs in group/ : /Execution lineage of group/,
  })));
  const name = scope === "detail" ? "acme/fix-login" : "job 3990fc52";
  await appears(() => region.queryByRole("button", { name }));

  invalidate = true;
  const key = scope === "detail" ? runGroupKey("dev-contributor", GROUP_ID) : runGroupLineageKey("dev-contributor", GROUP_ID, 50, null);
  let refresh: Promise<void> | undefined;
  await act(async () => {
    refresh = client.invalidateQueries({ queryKey: key, exact: true });
    await started.promise;
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  const evidence = scope === "detail" ? "acme/fix-login" : "current · pending";
  expect(region.getByText(evidence)).toBeVisible();
  expect(region.queryByRole("button", { name })).toBeNull();
  expect(region.queryByRole("link", { name })).toBeNull();
  await act(async () => {
    pending.resolve(Response.json({ ...(scope === "detail" ? wire : lineage), workbench_targets: { tasks: [], jobs: {} } }));
    await refresh;
  });
  expect(region.getByText(evidence)).toBeVisible();
  expect(region.queryByRole("button", { name })).toBeNull();

  invalidate = false;
  await act(async () => { await client.invalidateQueries({ queryKey: key, exact: true }); });
  const restored = await appears(() => region.queryByRole("button", { name }));
  expect(push).not.toHaveBeenCalled();
  const target = `/tasks/${lineageItem.task_id}`;
  expect(await activated(restored)).toBe(scope === "detail" ? target : `${target}?job=${lineageItem.job_id}`);
});

/** Alerts whose text is exactly the recheck's message, in document order. */
function recheckAlerts(message: string) {
  return screen.queryAllByRole("alert").filter((alert) => alert.textContent === message);
}

/** The table inside the tab's live stream, so a recheck can finish. */
function renderLiveTable(client = createQueryClient()) {
  installFakeEventSource();
  const { Wrapper } = liveWrapper(client);
  render(<Wrapper><RunGroupsTable devUserId="dev-contributor" source={datasetSource(DATASET_ID)} /></Wrapper>);
}

it.each(["cleared", "retained"])("shows one alert when a lineage workbench recheck answers 404 with %s cache data", async (cache) => {
  const message = "Run-group lineage request failed with HTTP 404";
  const wire = groupWire();
  const lineage = { items: [lineageItem], total: 1, limit: 50, next_cursor: null };
  let fail = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === apiUrl(`/run-groups/${GROUP_ID}`)) return Response.json({ ...wire, workbench_targets: groupWorkbenchTargets });
    if (!path.includes("/lineage?")) return pageResponse(wire);
    if (fail) return Response.json({ detail: "missing" }, { status: 404 });
    return Response.json({ ...lineage, workbench_targets: groupWorkbenchTargets });
  }));
  // The normal client drops a 404's data. Keep it in the second case to test the row's own error guard.
  const client = cache === "cleared" ? createQueryClient() : new QueryClient({ defaultOptions: { queries: { retry: false } } });
  renderLiveTable(client);
  await expandGroup();
  const region = within(await appears(() => screen.queryByRole("region", { name: /Execution lineage of group/ })));
  const button = await appears(() => region.queryByRole("button", { name: "job 3990fc52" }));
  expect(region.getByText("current · pending")).toBeVisible();
  await act(async () => { markReady(); });

  fail = true;
  act(() => { fireEvent.click(button); });
  await appears(() => recheckAlerts(message)[0] ?? null);
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(recheckAlerts(message)).toHaveLength(1);
  const cached = client.getQueryData(runGroupLineageKey("dev-contributor", GROUP_ID, 50, null));
  expect(cached !== undefined).toBe(cache === "retained");
  expect(screen.queryByText("current · pending")).toBeNull();
  expect(screen.queryByRole("region", { name: /Execution lineage of group/ })).toBeNull();
  expect(push).not.toHaveBeenCalled();
});

it("shows one alert when a detail workbench recheck answers 404", async () => {
  const message = "Run group request failed with HTTP 404";
  const summary: Record<string, unknown> = { ...groupWire() };
  delete summary.children;
  delete summary.harbor_aggregates;
  replica.rows = [{ groupId: GROUP_ID, summary: { ...summary, has_nonterminal_child: false, has_analyzable_slots: false } }];
  const wire = groupWire();
  let fail = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return fail ? new Response("", { status: 404 }) : Response.json({ ...wire, workbench_targets: groupWorkbenchTargets });
    }
    if (path.includes("/lineage?")) return Response.json({ items: [lineageItem], total: 1, limit: 50, next_cursor: null, workbench_targets: groupWorkbenchTargets });
    return pageResponse(wire);
  }));
  renderLiveTable();
  await expandGroup();
  const region = within(await appears(() => screen.queryByRole("region", { name: /Jobs in group/ })));
  const button = await appears(() => region.queryByRole("button", { name: "acme/fix-login" }));
  await act(async () => { markReady(); });

  fail = true;
  act(() => { fireEvent.click(button); });
  await appears(() => recheckAlerts(message)[0] ?? null);
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(recheckAlerts(message)).toHaveLength(1);
  expect(push).not.toHaveBeenCalled();
});

/** A lineage page opens at its first execution, even one React Query serves from cache. */
it("opens each lineage page at its top", async () => {
  /** One current lineage execution for `job`, the only field the two pages differ in. */
  const item = (job: string) => ({
    slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    task_ordinal: 0,
    target_ordinal: 0,
    sample_ordinal: 0,
    attempt_number: 0,
    job_id: job,
    predecessor_job_id: null,
    status: "pending",
    reason_code: null,
    failure_reason: null,
    operator_retry_reason: null,
    next_attempt_at: null,
    automatic_retry_decision: null,
    automatic_retry_state: "not_applicable",
    automatic_retry_error: null,
    automatic_retry_evaluated_at: null,
    is_current: true,
  });
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (!url.includes("/lineage?")) return Promise.resolve(pageResponse(groupWire()));
    const second = url.includes("cursor=page-2");
    return Promise.resolve(new Response(JSON.stringify({
      items: [item(second ? "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10" : "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10")],
      total: 51,
      limit: 50,
      next_cursor: second ? null : "page-2",
    }), { status: 200, headers: { "content-type": "application/json" } }));
  }));
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  const name = `Execution lineage of group ${GROUP_ID.slice(0, 8)}`;

  await screen.findByRole("region", { name });
  fireEvent.click(screen.getByRole("button", { name: "Next lineage" }));
  expect(await screen.findByText("page 2 · 51 retained executions")).toBeInTheDocument();
  // Page 1 is cached now, so going back renders it without a loading state.
  screen.getByRole("region", { name }).scrollTop = 120;
  fireEvent.click(screen.getByRole("button", { name: "Previous lineage" }));
  expect(await screen.findByText("page 1 · 51 retained executions")).toBeInTheDocument();
  expect(screen.getByRole("region", { name }).scrollTop).toBe(0);
});

const OTHER_GROUP = "83e9790c-66c5-489b-90de-09fe18ed07fa";
const FOREIGN_GROUP = "93e9790c-66c5-489b-90de-09fe18ed07fa";

/** A `POST /run-groups/{id}/additional-gradings` answer, as RunGroupAdditionalGradingRead writes it. */
function addJudgeAnswer(groupId: string, dryRun: boolean, toGrade: number, skipped: number) {
  return {
    group_id: groupId, dry_run: dryRun, replayed: false, to_grade_count: toGrade, queued_count: dryRun ? 0 : toGrade,
    skipped_count: skipped, refused_count: 0, job_ids: dryRun ? [] : Array.from({ length: toGrade }, (_, i) => `${i}a0a0a0a-0000-4000-8000-000000000000`),
    skipped_reasons: skipped ? { "not scored": skipped } : {}, refused_reasons: {}, estimated_usd: (0.1 * toGrade).toFixed(2),
  };
}

it("adds a judge to every selected group, anyone's: preview the counts, then queue with one key per group", async () => {
  const posts: { groupId: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const match = /run-groups\/([^/]+)\/additional-gradings$/.exec(url);
    if (match && init?.method === "POST") {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      posts.push({ groupId: match[1], body });
      const [toGrade, skipped] = match[1] === GROUP_ID ? [2, 1] : [1, 0];
      return Promise.resolve(Response.json(addJudgeAnswer(match[1], body.dry_run as boolean, toGrade, skipped)));
    }
    return Promise.resolve(pageOf([
      groupWire(), groupWire({ group_id: OTHER_GROUP }), groupWire({ group_id: FOREIGN_GROUP, submitted_by: "dev-admin" }),
    ]));
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  renderTable(client);

  // Every group the viewer sees is selectable, another user's too; select-all takes all three.
  await screen.findByRole("checkbox", { name: `Select run group ${GROUP_ID.slice(0, 8)}` });
  expect(screen.getByRole("checkbox", { name: `Select run group ${FOREIGN_GROUP.slice(0, 8)}` })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select every run group on this page" }));
  fireEvent.click(screen.getByRole("button", { name: "Add a judge to 3 selected" }));
  const panel = screen.getByRole("region", { name: "Add a judge" });
  expect(panel).toHaveTextContent("with the judge you pick, without rerunning agents and without changing the counted score");

  fireEvent.click(within(panel).getByRole("button", { name: "Preview for 3 groups" }));
  expect(await within(panel).findByRole("status")).toHaveTextContent("3 groups · 4 trials to grade · 1 skipped · 0 refused · estimated $0.40");
  expect(panel).toHaveTextContent("1 × not scored");
  expect(posts.map((p) => [p.groupId, p.body.dry_run]).sort()).toEqual([[GROUP_ID, true], [OTHER_GROUP, true], [FOREIGN_GROUP, true]].sort());

  fireEvent.click(within(panel).getByRole("button", { name: "Queue 4 gradings" }));
  await waitFor(() => expect(within(panel).getByRole("status")).toHaveTextContent("Queued 4 gradings across 3 groups; 1 skipped, 0 refused."));
  const queued = posts.filter((p) => p.body.dry_run === false);
  expect(queued.map((p) => p.groupId).sort()).toEqual([GROUP_ID, OTHER_GROUP, FOREIGN_GROUP].sort());
  expect(queued[0].body).toMatchObject({ env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.4" }, judge_credential_id: "cred-1" });
  // Each group's request carries its own key, never a dry run's.
  const keys = new Set(posts.map((p) => p.body.idempotency_key));
  expect(keys.size).toBe(6);
  // Analyze's cached snapshots are refetched, so the queued gradings show there as they finish.
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["indexed-observability"] });
});

it("offers the one-group shortcut beside the row's other actions, on anyone's group", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageOf([groupWire(), groupWire({ group_id: FOREIGN_GROUP, submitted_by: "dev-admin" })])));
  renderTable();

  fireEvent.click(await screen.findByText(GROUP_ID.slice(0, 8)));
  fireEvent.click(await screen.findByText(FOREIGN_GROUP.slice(0, 8)));
  const buttons = await screen.findAllByRole("button", { name: "Add a judge" });
  expect(buttons).toHaveLength(2);
  expect(buttons[0].closest("tr")!.previousElementSibling).toHaveTextContent(GROUP_ID.slice(0, 8));
  expect(buttons[0].parentElement).toHaveTextContent("Grades the group's completed trials again with the judge you pick");
  fireEvent.click(buttons[0]);
  expect(screen.getByRole("button", { name: "Preview for 1 group" })).toBeInTheDocument();
});

const VOID_TRIAL_IDS = [
  "ba3ae0e7-580b-46db-9795-c4673d2c5d6c",
  "5a39e867-742c-42f5-8bc9-c925f5c9f0fd",
];

/** Two void trials of one succeeded job, as the API names them; the agent finished in
 * the second, so it is regraded rather than rerun. */
const voidTrials = VOID_TRIAL_IDS.map((trial_id, index) => ({
  trial_id,
  exception_type: "TaskImageBuildError",
  outcome: "void",
  rerun: false,
  regrade: index === 1,
}));

it("names each void trial on its task row and lineage card, linked to its trial page", async () => {
  const counts = { scored: 3, void: 2, unscored: 0, failed: 0 };
  const lineageItem = {
    slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    task_ordinal: 0,
    target_ordinal: 0,
    sample_ordinal: 4,
    attempt_number: 0,
    job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    predecessor_job_id: null,
    status: "succeeded",
    reason_code: null,
    failure_reason: null,
    operator_retry_reason: null,
    next_attempt_at: null,
    automatic_retry_decision: null,
    automatic_retry_state: "not_applicable",
    automatic_retry_error: null,
    automatic_retry_evaluated_at: null,
    is_current: true,
    job_outcomes: counts,
    void_trials: voidTrials,
    job_slot_count: 5,
  };
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => Promise.resolve(
    String(input).includes("/lineage?")
      ? new Response(JSON.stringify({ items: [lineageItem], total: 1, limit: 50, next_cursor: null }), {
        status: 200, headers: { "content-type": "application/json" },
      })
      : pageResponse(groupWire({
        children: [{
          task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
          task_name: "acme/fix-login",
          job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
          current_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
          status: "succeeded",
          error: null,
          outcomes: counts,
          void_trials: voidTrials,
        }],
      })),
  )));
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));

  const jobs = await screen.findByRole("region", { name: `Jobs in group ${GROUP_ID.slice(0, 8)}` });
  const lineage = await screen.findByRole("region", { name: `Execution lineage of group ${GROUP_ID.slice(0, 8)}` });
  for (const region of [jobs, lineage]) {
    expect(await within(region).findByText("3 scored · 2 void")).toBeInTheDocument();
    for (const id of VOID_TRIAL_IDS) {
      expect(within(region).getByRole("link", { name: `void trial ${id.slice(0, 8)}` })).toHaveAttribute(
        "href", `/trials/${id}`,
      );
    }
    expect(within(region).getAllByText("TaskImageBuildError")).toHaveLength(2);
    expect(within(region).getAllByText("agent finished: regrade from its trial page")).toHaveLength(1);
  }
  expect(within(lineage).getByText("shared by 5 slots")).toBeInTheDocument();
});

it("offers one rerun of the void trials and posts the existing retry request", async () => {
  const bodies: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const json = (body: unknown, status = 200) => Promise.resolve(new Response(JSON.stringify(body), {
      status, headers: { "content-type": "application/json" },
    }));
    if (url.endsWith("/retry-state")) {
      return json({
        active_count: 0, pending_count: 0, retryable_count: 2, unavailable_count: 0,
        recoverable_count: 0, retryable_estimated_usd: "2", void_rerun_count: 2,
      });
    }
    if (url.includes("/lineage?")) return json({ items: [], total: 0, limit: 50, next_cursor: null });
    if (init?.method === "POST" && url.endsWith("/retry")) {
      bodies.push(JSON.parse(String(init.body)) as Record<string, unknown>);
      return json({
        group_id: GROUP_ID, affected_count: 2, created_count: 2, skipped_count: 0,
        replacement_job_ids: [], replayed: false,
      }, 202);
    }
    return Promise.resolve(pageResponse(groupWire()));
  }));
  renderTable(undefined, GROUP_ID);

  fireEvent.click(await screen.findByRole("button", { name: "Rerun 2 trials" }));

  await waitFor(() => expect(bodies).toHaveLength(1));
  expect(bodies[0]?.reason_codes).toContain("void_trial");
});

/** An open group's panel sits in its own row spanning every column, not in the group's row (#1818). */
it.each([
  ["dataset", undefined],
  ["custom benchmark", customBenchmarkSource(DATASET_ID)],
])("puts an open %s group's panel in its own row spanning every column", async (_kind, source) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire({ root_error: "x".repeat(400) }))));
  renderTable(undefined, undefined, source);

  const summary = await screen.findByText(GROUP_ID.slice(0, 8));
  const groupRow = summary.closest("tr")!;
  const columns = screen.getAllByRole("columnheader").length;
  expect(groupRow.nextElementSibling).toHaveClass("hidden");
  fireEvent.click(summary);

  const panelRow = (await screen.findByRole("alert", { name: "Run group failure" })).closest("tr")!;
  expect(panelRow).not.toBe(groupRow);
  expect(groupRow.nextElementSibling).toBe(panelRow);
  expect(panelRow).not.toHaveClass("hidden");
  expect(groupRow.cells).toHaveLength(columns);
  expect(panelRow.cells).toHaveLength(1);
  expect(panelRow.cells[0]).toHaveAttribute("colspan", String(columns));
  // jsdom lays out nothing, so these pin the classes only. Real-page widths were measured in the #1818
  // page walk; no browser test layer exists since Playwright was retired on 2026-09-10.
  expect(panelRow.cells[0]).toHaveClass("[overflow-wrap:anywhere]");
  const contained = panelRow.cells[0].firstElementChild as HTMLElement;
  expect(panelRow.cells[0].children).toHaveLength(1);
  expect(contained).toHaveClass("[contain:inline-size]");
  expect(within(contained).getByRole("region", { name: /^Jobs in group/ })).toBeInTheDocument();
  expect(within(contained).getByText("execution lineage")).toBeInTheDocument();
  expect(panelRow.cells[0].id).not.toBe("");
  expect(summary).toHaveAttribute("aria-controls", panelRow.cells[0].id);
  expect(within(groupRow).queryByText("open durable group")).toBeNull();
  expect(within(panelRow).getByText("open durable group")).toBeInTheDocument();

  fireEvent.click(summary);
  await waitFor(() => expect(panelRow).toHaveClass("hidden"));
});

const FINGERPRINT = { version: "ge.comparison-fingerprint/v1", digest: `sha256:${"c".repeat(64)}` };
const SETTLED = { queued_count: 0, running_count: 0, terminal_count: 3, succeeded_count: 3, failed_count: 0, cancelled_count: 0 };
const RUNNING = { queued_count: 0, running_count: 1, terminal_count: 0, succeeded_count: 0, failed_count: 0, cancelled_count: 0 };

/** A group's wire read, settled or running, with one child in the matching status. */
function expandGroupWire(running: boolean) {
  return groupWire({
    stockout: null,
    comparison_fingerprint: FINGERPRINT,
    progress: running ? RUNNING : SETTLED,
    children: [{
      task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      task_name: "acme/fix-login",
      job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      current_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      status: running ? "running" : "succeeded",
      error: null,
    }],
  });
}

/** The stored summary row Zero publishes for that group: the read without its detail fields. */
function zeroGroupRow(running: boolean) {
  const summary: Record<string, unknown> = { ...expandGroupWire(running) };
  delete summary.children;
  delete summary.harbor_aggregates;
  return { groupId: GROUP_ID, summary: { ...summary, has_nonterminal_child: running, has_analyzable_slots: true } };
}

/** Answer the list over REST when `listed`, and count each read an expanded panel makes. */
function stubExpandReads(running: boolean, cohortRefusal?: string, listed?: ReturnType<typeof groupWire>) {
  const counts = { detail: 0, cohort: 0, retryState: 0, lineage: 0 };
  /** One JSON answer with this status. */
  const json = (body: unknown, status = 200) =>
    Promise.resolve(new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      counts.detail += 1;
      return json(expandGroupWire(running));
    }
    if (url.includes(`/run-groups/${GROUP_ID}/cohort`)) {
      counts.cohort += 1;
      if (cohortRefusal) return json({ detail: cohortRefusal }, 409);
      return json({ comparison_fingerprint: FINGERPRINT, run_count: 2, contributor_count: 1, limit: 50, offset: 0, members: [] });
    }
    if (url.endsWith(`/run-groups/${GROUP_ID}/retry-state`)) {
      counts.retryState += 1;
      return json({ active_count: 0, pending_count: 0, retryable_count: 0, unavailable_count: 0, recoverable_count: 0, retryable_estimated_usd: "0", can_run_again: true });
    }
    if (url.includes(`/run-groups/${GROUP_ID}/lineage`)) {
      counts.lineage += 1;
      return json({ items: [], total: 0, limit: 50, next_cursor: null });
    }
    return listed ? Promise.resolve(pageOf([listed])) : json({ items: [], total: 0, limit: 50, offset: 0 });
  }));
  return counts;
}

/** Mount the table inside the tab's live stream, expand the group, and wait for its stream to hear it. */
async function expandLive(
  counts: ReturnType<typeof stubExpandReads>,
  first: Partial<ReturnType<typeof stubExpandReads>>,
  client?: QueryClient,
) {
  const { Wrapper } = liveWrapper(client);
  render(<Wrapper><RunGroupsTable devUserId="dev-contributor" source={datasetSource(DATASET_ID)} /></Wrapper>);
  fireEvent.click(await screen.findByText(GROUP_ID.slice(0, 8)));
  await waitFor(() => expect(counts).toMatchObject(first));
  await waitFor(() => expect(streamSubjects()).toEqual(expect.arrayContaining([`run_group:${GROUP_ID}`, `run_group_retry:${GROUP_ID}`])));
}

it.each([
  ["a cohort", undefined, /2 graded runs/],
  ["a cohort refusal", "Not comparable: every run must finish with a graded result.", /Not comparable/],
] as const)("reads a settled Zero row's panel once when its stream is ready, and again on each frame (%s)", async (_case, refusal, cohortText) => {
  installFakeEventSource();
  replica.rows = [zeroGroupRow(false)];
  const counts = stubExpandReads(false, refusal);
  await expandLive(counts, { detail: 1, cohort: 1, retryState: 1, lineage: 1 });
  expect(await screen.findByText(cohortText)).toBeVisible();

  await act(async () => { markReady(); await new Promise((resolve) => setTimeout(resolve)); });
  expect(counts).toEqual({ detail: 1, cohort: 1, retryState: 1, lineage: 1 });

  await act(async () => { emitChange([`run_group_retry:${GROUP_ID}`]); });
  await waitFor(() => expect(counts).toEqual({ detail: 1, cohort: 1, retryState: 2, lineage: 1 }));
  await act(async () => { emitChange([`run_group:${GROUP_ID}`]); });
  await waitFor(() => expect(counts).toEqual({ detail: 2, cohort: 2, retryState: 2, lineage: 2 }));
});

it("re-reads a settled Zero row's cached panel at ready after a collapse, since no stream heard it meanwhile", async () => {
  installFakeEventSource();
  replica.rows = [zeroGroupRow(false)];
  const counts = stubExpandReads(false);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000 } } });
  await expandLive(counts, { detail: 1, cohort: 1, retryState: 1, lineage: 1 }, client);
  await act(async () => { markReady(); await new Promise((resolve) => setTimeout(resolve)); });

  fireEvent.click(screen.getByText(GROUP_ID.slice(0, 8)));
  await waitFor(() => expect(streamSubjects()).toEqual([]));
  fireEvent.click(screen.getByText(GROUP_ID.slice(0, 8)));
  await waitFor(() => expect(streamSubjects()).toEqual(expect.arrayContaining([`run_group:${GROUP_ID}`, `run_group_retry:${GROUP_ID}`])));
  expect(counts).toEqual({ detail: 1, cohort: 1, retryState: 1, lineage: 1 });

  await act(async () => { markReady(); });
  await waitFor(() => expect(counts).toEqual({ detail: 2, cohort: 2, retryState: 2, lineage: 2 }));
});

it.each([
  ["a running Zero row", true, undefined],
  ["a REST-listed row", false, expandGroupWire(false)],
] as const)("keeps the existing ready re-reads for %s", async (_case, running, listed) => {
  installFakeEventSource();
  replica.rows = listed ? undefined : [zeroGroupRow(running)];
  const counts = stubExpandReads(running, undefined, listed);
  await expandLive(counts, { retryState: 1, lineage: 1 });
  const before = { ...counts };

  await act(async () => { markReady(); });
  await waitFor(() => expect(counts).toEqual({
    detail: listed ? 1 : before.detail * 2,
    cohort: before.cohort * 2,
    retryState: 2,
    lineage: 2,
  }));
});

const FIX_LOGIN = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const ADD_CACHE = "238920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const PENDING_JOB = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const RUNNING_JOB = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const FINISHED_JOB = "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const TEAM_JOB = "6990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const OTHER_TEAM_JOB = "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

/** One lineage row as the lineage page returns it. */
function lineageWire(jobId: string, taskId: string, status: string, isCurrent = true, round = 0) {
  return {
    slot_id: `00000000-0000-4000-8000-${jobId.slice(0, 4)}0000000${round}`, task_id: taskId, task_ordinal: 0,
    target_ordinal: 0, sample_ordinal: round, attempt_number: 0, job_id: jobId, predecessor_job_id: null,
    status, reason_code: null, failure_reason: null, operator_retry_reason: null, next_attempt_at: null,
    automatic_retry_decision: null, automatic_retry_state: "not_applicable", automatic_retry_error: null,
    automatic_retry_evaluated_at: null, is_current: isCurrent,
  };
}

/** Answer the group, its lineage page and each cancel request, refusing the cancel with `refusal` if given. */
function stubCancel(group = groupWire(), lineage: readonly ReturnType<typeof lineageWire>[] = [], refusal?: string) {
  const cancels: string[] = [];
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/cancel")) {
      cancels.push(`${init?.method} ${url}`);
      const jobId = url.split("/").at(-2);
      return Promise.resolve(refusal
        ? new Response(JSON.stringify({ detail: refusal }), { status: 403 })
        : new Response(JSON.stringify({ job_id: jobId, submitted_at: "2026-08-31T15:00:00Z", kind: "trial", status: "running", cancel_requested_at: "2026-08-31T15:02:00Z" }), { status: 200 }));
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(new Response(JSON.stringify({ items: lineage, total: lineage.length, limit: 50, next_cursor: null }), { status: 200 }));
    }
    return Promise.resolve(pageResponse(group));
  }));
  return cancels;
}

/** Expand the one listed group and return its list of task rows. */
async function taskRows() {
  renderTable();
  fireEvent.click(await screen.findByText("63e9790c"));
  return screen.findByRole("region", { name: "Jobs in group 63e9790c" });
}

/** The labels of the job Cancel buttons a section offers. */
const cancelNames = (section: HTMLElement) =>
  within(section).queryAllByRole("button", { name: /^Cancel run / }).map((button) => button.getAttribute("aria-label"));

it("cancels only the pressed trial's job, and offers no Cancel on a finished trial", async () => {
  const cancels = stubCancel();
  const rows = await taskRows();

  expect(cancelNames(rows)).toEqual(["Cancel run 3990fc52", "Cancel run 4990fc52"]);
  expect(within(rows).queryByRole("button", { name: `Cancel run ${FINISHED_JOB.slice(0, 8)}` })).toBeNull();
  fireEvent.click(within(rows).getByRole("button", { name: "Cancel run 4990fc52" }));

  expect(await within(rows).findByText("cancel requested")).toBeVisible();
  expect(cancels).toEqual([`POST ${apiUrl(`/jobs/${RUNNING_JOB}/cancel`)}`]);
  expect(cancelNames(rows)).toEqual(["Cancel run 3990fc52"]);
  expect(cancels.join()).not.toContain(PENDING_JOB);
});

it("offers a row Cancel to the launcher or an admin and to nobody else", async () => {
  stubCancel(groupWire({ submitted_by: "someone-else" }));
  const rows = await taskRows();

  expect(within(rows).getByText("acme/add-cache")).toBeInTheDocument();
  expect(cancelNames(rows)).toEqual([]);
  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
  expect(cancelNames(rows)).toEqual(["Cancel run 3990fc52", "Cancel run 4990fc52"]);
});

it("offers Cancel on each running job of a task that has several, in its lineage rows only", async () => {
  const [first] = groupWire().children;
  const cancels = stubCancel(
    groupWire({ children: [{ ...first, status: "running", current_job_id: null }, groupWire().children[1]] }),
    [
      lineageWire(TEAM_JOB, FIX_LOGIN, "running"),
      lineageWire(OTHER_TEAM_JOB, FIX_LOGIN, "succeeded", true, 1),
      lineageWire(PENDING_JOB, FIX_LOGIN, "running", false, 2),
      lineageWire(RUNNING_JOB, ADD_CACHE, "running"),
    ],
  );
  const rows = await taskRows();
  const lineage = await screen.findByRole("region", { name: "Execution lineage of group 63e9790c" });

  expect(cancelNames(rows)).toEqual(["Cancel run 4990fc52"]);
  expect(cancelNames(lineage)).toEqual(["Cancel run 6990fc52"]);
  fireEvent.click(within(lineage).getByRole("button", { name: "Cancel run 6990fc52" }));
  expect(await within(lineage).findByText("cancel requested")).toBeVisible();
  expect(cancels).toEqual([`POST ${apiUrl(`/jobs/${TEAM_JOB}/cancel`)}`]);
});

it("shows the server's refusal on the trial's row and keeps its Cancel", async () => {
  stubCancel(groupWire(), [], "job not yours to cancel");
  const rows = await taskRows();

  fireEvent.click(within(rows).getByRole("button", { name: "Cancel run 4990fc52" }));

  const refusal = await within(rows).findByText("job not yours to cancel");
  expect(refusal).toHaveAttribute("role", "alert");
  expect(within(refusal.closest("li")!).getByRole("button", { name: "Cancel run 4990fc52" })).toBeEnabled();
  expect(within(rows).queryByText("cancel requested")).toBeNull();
});

it("names no model for a team target that recorded none, and still does for a single agent", async () => {
  const targets = [{ harness: "team-harness", model_name: null }, { harness: "codex", model_name: null }];
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageOf([groupWire({ targets })])));
  renderTable();

  expect(await screen.findByText("team-harness")).toBeInTheDocument();
  expect(screen.getAllByText("runtime default")).toHaveLength(1);
});
