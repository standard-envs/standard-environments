import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as campaignsApi from "@/data/campaigns-client";
import * as clientApi from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
import * as runGroupsApi from "@/data/run-groups-client";
import {
  leaderboardConfigurationFromWire,
  leaderboardConfigurationWireSchema,
  type RoundCompletion,
} from "@/data/dataset-client";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { storedPageSchema } from "@/data/custom-benchmark-leaderboard";
import { storedModelGroupPageSchema } from "@/data/leaderboard-model-groups";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";
import type { AgentRosterEntry } from "@/contracts";

import { CONVERT_OWN_ROUTE } from "@/lib/campaign-copy";

import {
  IncompleteRoundProgress,
  RowRoundProgress,
  incompleteRowRounds,
  type RoundRow,
  type RowRound,
} from "./round-completion";

const { push } = vi.hoisted(
  /** The router push a started campaign navigates with. */ () => ({
    push: vi.fn(),
  }),
);
vi.mock(
  "next/navigation",
  /** Record where a started campaign navigates. */ () => ({
    useRouter: () => ({ push }),
  }),
);

const TASK = "0d6f3c1e-9a2b-4c7d-8e5f-1a2b3c4d5e6f";
const CONFIGURATION = leaderboardConfigurationFromWire(
  leaderboardConfigurationWireSchema.parse(roundWire().configuration),
);

/** A leaderboard row as the private and model-group pages carry it. */
function row(overrides: Partial<RoundRow> = {}): RoundRow {
  return {
    configuration: CONFIGURATION,
    completed_rounds: 0,
    covered_tasks: 3,
    next_round_covered_tasks: 0,
    task_count: 4,
    mean_score: 0.5,
    evidence: [],
    ...overrides,
  };
}

/** The private Standard target a row's round completes. */
function standard(roundNumber: number): RowRound["target"] {
  return {
    kind: "standard",
    benchmarkId: "bm-1",
    configurationId: `row-${roundNumber}`,
    roundNumber,
    groupId: null,
    partitionId: null,
  };
}

/** A model group's round target on a Community benchmark or a Library dataset. */
function modelGroup(
  ownerKind: "custom" | "dataset",
  roundNumber: number,
): RowRound["target"] {
  return {
    kind: "modelGroup",
    ownerKind,
    ownerId: "bm-1",
    audience: "public",
    modelGroupId: "mg-1",
    roundNumber,
  };
}

/** Render the panel for `rounds` inside a query client; `rerender` re-renders it. */
function mount(rounds: readonly RowRound[], convertible = false) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  /** The panel for `next` inside the test's query client. */
  const panel = (next: readonly RowRound[]) => (
    <QueryClientProvider client={client}>
      <RowRoundProgress
        rounds={next}
        runsHref={(groupId) =>
          `/benchmarks/custom/bm-1?view=runs&group=${groupId}`
        }
        convertible={convertible}
      />
    </QueryClientProvider>
  );
  const { rerender } = render(panel(rounds));
  return {
    client,
    rerender: (next: readonly RowRound[]) => rerender(panel(next)),
  };
}

/** A picked agent's roster row at `version`; `listing` names a credential whose
 *  model list the main VM is still producing. */
function rosterRow(
  name: string,
  version?: string,
  listing?: string,
): AgentRosterEntry {
  return {
    name,
    listedVersion: version,
    modelCatalog: { choices: [] },
    credentialChoices: listing
      ? [
          {
            credentialId: listing,
            modelCatalog: {
              choices: [],
              userListed: true,
              freshness: "unavailable",
              reason: "listing",
            },
          },
        ]
      : [],
  } as unknown as AgentRosterEntry;
}

beforeEach(
  /** Every confirm reads its agent's roster row; a listed one holds nothing. */ () => {
    vi.spyOn(clientApi, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [],
      unreadable: [],
    });
    vi.spyOn(clientApi, "fetchAgentModels").mockImplementation(
      async (name, _signal, version) => rosterRow(name, version),
    );
  },
);

afterEach(
  /** Unmount the panel and restore every spied API. */ () => {
    cleanup();
    vi.restoreAllMocks();
    push.mockReset();
  },
);

describe(
  "incompleteRowRounds",
  /** Which rounds a page's rows offer. */ () => {
    it.each(
      (["standard", "custom", "dataset"] as const).flatMap((kind) =>
        [0, 0.5].map((score) => ({ kind, score })),
      ),
    )(
      "shows a split $kind page's next-round mean $score",
      /** A part-free page keeps zero and positive aggregates. */ ({
        kind,
        score,
      }) => {
        const { evidence: _evidence, ...source } = fixture.items[0];
        void _evidence;
        const split = {
          ...source,
          completed_rounds: 1,
          covered_tasks: 3,
          task_count: 3,
          next_round_covered_tasks: 1,
          next_round_score: score,
          evidence_count: 4,
          evidence_part: "part",
        };
        const page = {
          ...fixture,
          items: [
            kind !== "standard"
              ? { ...split, model_group_id: TASK, model_group_name: "Model A" }
              : split,
          ],
          incomplete: [],
        };
        const rows =
          kind !== "standard"
            ? storedModelGroupPageSchema.parse(page).items
            : storedPageSchema.parse(page).items;
        mount(
          incompleteRowRounds(
            rows,
            /** Name the next round's target. */ (_row, number) =>
              kind === "standard" ? standard(number) : modelGroup(kind, number),
          ),
        );
        expect(
          screen.getByText(`Mean so far ${score.toFixed(4)}`),
        ).toBeInTheDocument();
      },
    );
    it(
      "offers each row's partly covered next round, most covered first",
      /** Round 1 for a row with no complete round, else the one after its last. */ () => {
        const rounds = incompleteRowRounds(
          [
            row({ covered_tasks: 1 }),
            row({ covered_tasks: 4 }),
            row({
              completed_rounds: 1,
              covered_tasks: 4,
              next_round_covered_tasks: 2,
              evidence: [
                { round_number: 2, score: 0.2 },
                { round_number: 2, score: 0.4 },
                { round_number: 1, score: 1 },
              ],
            }),
          ],
          (_row, roundNumber) => standard(roundNumber),
        );

        expect(
          rounds.map((round) => [round.roundNumber, round.coveredTaskCount]),
        ).toEqual([
          [2, 2],
          [1, 1],
        ]);
        // A later round means only its own grades, never the complete rounds' mean.
        expect(rounds[0]?.scoreSoFar).toBeCloseTo(0.3);
        expect(rounds[1]?.scoreSoFar).toBe(0.5);
      },
    );
  },
);

it(
  "reopens Library completion with the displayed key after the round changes",
  /** Switch rounds without changing the digest or panel position. */ async () => {
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const datasetId = "22222222-2222-4222-8222-222222222222";
    const launch = {
      dataset_id: datasetId,
      selection: { mode: "subset", task_ids: [TASK] },
      run: {
        agents: ["codex"],
        models: ["openai/gpt-test"],
        agent_options: { reasoning_effort: "high" },
        sandbox: { provider: "docker" },
        harness_versions: { codex: "0.155.0" },
      },
    };
    const ready = {
      kind: "ready",
      missingTaskCount: 1,
      regrades: [],
      harnessVersions: ["0.155.0"],
      harnessVersion: "0.155.0",
    } as const;
    const plan = vi
      .spyOn(datasetApi, "fetchRoundCompletion")
      .mockResolvedValueOnce({
        ...ready,
        requests: [{ ...launch, idempotency_key: "complete-round:one" }],
      })
      .mockResolvedValue({
        ...ready,
        requests: [{ ...launch, idempotency_key: "complete-round:two" }],
      });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroupBody")
      .mockResolvedValue({
        groupId: "11111111-1111-4111-8111-111111111111",
      } as runGroupsApi.RunGroup);
    const baseKey = {
      config_digest: CONFIGURATION.digest,
      round_pool: "community",
    };
    /** Render a new offer at the same position in the same query client. */
    const panel = (roundNumber: number) => (
      <QueryClientProvider client={client}>
        <IncompleteRoundProgress
          datasetId={datasetId}
          progress={{
            configuration: {
              ...CONFIGURATION,
              harnessVersion: "0.155.0",
              credentialSource: null,
              judges: [],
            },
            contributors: [],
            roundNumber,
            roundKey: { ...baseKey, round_number: roundNumber },
            coveredTaskCount: 3,
            olderVersionTaskCount: 0,
            taskCount: 4,
            latestCompletedAt: "2026-11-27T00:00:00Z",
            missingTaskTotal: 1,
            missingTaskLimit: 20,
            missingTaskOffset: 0,
            missingTasks: [{ taskId: TASK, name: "task-1", taskVersion: 1 }],
          }}
          incompleteRoundTotal={2}
          incompleteRoundOffset={0}
          onIncompleteOffsetChange={vi.fn()}
          onMissingOffsetChange={vi.fn()}
        />
      </QueryClientProvider>
    );
    const { rerender } = render(panel(1));
    await user.click(
      screen.getByRole("button", { name: "Complete this round (1 task)" }),
    );
    await screen.findByRole("group", { name: "Confirm round completion" });
    expect(
      plan,
      "The Library action did not pass the first panel key",
    ).toHaveBeenLastCalledWith(
      expect.objectContaining({
        roundKey: { ...baseKey, round_number: 1 },
      }),
      null,
      null,
      null,
    );

    rerender(panel(2));
    expect(
      screen.queryByRole("group", { name: "Confirm round completion" }),
      "The replacement round kept the old confirmation",
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Complete this round (1 task)" }),
    );
    await screen.findByRole("group", { name: "Confirm round completion" });
    expect(plan).toHaveBeenLastCalledWith(
      expect.objectContaining({
        roundKey: { ...baseKey, round_number: 2 },
      }),
      null,
      null,
      null,
    );

    await user.click(screen.getByRole("button", { name: "Launch 1 task" }));
    expect(plan).toHaveBeenCalledTimes(3);
    expect(
      plan,
      "Launch did not re-read round two's full key",
    ).toHaveBeenLastCalledWith(
      expect.objectContaining({
        roundKey: { ...baseKey, round_number: 2 },
      }),
      null,
      null,
      null,
    );
    await screen.findByRole("link", { name: "Open run group" });
    expect(submit).toHaveBeenCalledTimes(1);
    expect(
      submit,
      "The reopened Library round did not submit its planned task and setup",
    ).toHaveBeenCalledWith({
      dataset_id: datasetId,
      selection: { mode: "subset", task_ids: [TASK] },
      idempotency_key: "complete-round:two",
      run: {
        agents: ["codex"],
        models: ["openai/gpt-test"],
        agent_options: { reasoning_effort: "high" },
        sandbox: { provider: "docker" },
        harness_versions: { codex: "0.155.0" },
      },
    });
  },
);

describe(
  "RowRoundProgress",
  /** The panel a private or model-group page shows. */ () => {
    it(
      "plans the row's round, offers the group's CLI versions, and posts the picked plan",
      /** A pooled row's confirm re-plans on the picked version and launches that plan. */ async () => {
        const user = userEvent.setup();
        const request = {
          idempotency_key: "complete-round:private",
          selection: { mode: "subset", task_ids: [TASK] },
          run: {},
        };
        const plan = vi
          .spyOn(datasetApi, "fetchRoundCompletion")
          .mockImplementation(async (_target, _judge, version) => ({
            kind: "ready",
            missingTaskCount: 1,
            requests: [
              {
                ...request,
                run: { harness_versions: { codex: version ?? "0.155.0" } },
              },
            ],
            regrades: [],
            harnessVersions: ["0.156.1", "0.155.0"],
            harnessVersion: version ?? "0.155.0",
            missingTasks: [{ taskId: TASK, name: "task-1", taskVersion: 1 }],
          }));
        const submit = vi
          .spyOn(runGroupsApi, "submitRunGroupBody")
          .mockResolvedValue({
            groupId: "11111111-1111-4111-8111-111111111111",
          } as runGroupsApi.RunGroup);
        const gap = vi.spyOn(datasetApi, "fetchRoundGap");
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        const round = screen.getByRole("region", {
          name: "Incomplete benchmark round",
        });
        expect(round).toHaveTextContent("Closest incomplete round");
        expect(round).toHaveTextContent("3/4 tasks complete · 1 remaining");
        // The missing list is read only when opened, so the panel at rest reads nothing.
        expect(gap).not.toHaveBeenCalled();
        await user.click(
          within(round).getByRole("button", {
            name: "Complete this round (1 task)",
          }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Confirm round completion",
        });
        expect(plan).toHaveBeenLastCalledWith(standard(1), null, null, null);
        expect(
          within(confirm).getByRole("link", { name: "task-1" }),
        ).toHaveAttribute("href", `/tasks/${TASK}`);
        await user.selectOptions(
          within(confirm).getByRole("combobox", { name: "CLI version" }),
          "0.156.1",
        );
        await waitFor(() =>
          expect(plan).toHaveBeenLastCalledWith(
            standard(1),
            null,
            "0.156.1",
            null,
          ),
        );
        await user.click(
          within(confirm).getByRole("button", { name: "Launch 1 task" }),
        );

        await waitFor(() =>
          expect(submit).toHaveBeenCalledWith({
            ...request,
            run: { harness_versions: { codex: "0.156.1" } },
          }),
        );
        expect(
          await screen.findByRole("link", { name: "Open run group" }),
        ).toHaveAttribute(
          "href",
          "/benchmarks/custom/bm-1?view=runs&group=11111111-1111-4111-8111-111111111111",
        );
      },
    );

    // Review finding (file length) shown invalid: length alone is not a defect here, so the
    // held-round tests stay beside the other RowRoundProgress tests for the panel they cover.
    /** Round 1 at 2/4 alone, then a re-read where round 2 at 3/4 sorts first. */
    const reorderedRows = () => {
      const first = row({ covered_tasks: 2 });
      const second = row({
        completed_rounds: 1,
        covered_tasks: 4,
        next_round_covered_tasks: 3,
      });
      return {
        before: incompleteRowRounds([first], (_row, roundNumber) =>
          standard(roundNumber),
        ),
        after: incompleteRowRounds([first, second], (_row, roundNumber) =>
          standard(roundNumber),
        ),
      };
    };

    it(
      "keeps an open confirm and its cap when a re-read puts another round first",
      /** A row page's re-read must not drop the picks in an open confirm. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 2,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:row-held",
              run: { max_concurrency: 2 },
            },
          ],
        });
        const { before, after } = reorderedRows();
        const { rerender } = mount(before);
        await user.click(
          screen.getByRole("button", { name: "Complete this round (2 tasks)" }),
        );
        const cap = await screen.findByRole("spinbutton", {
          name: "Tasks at a time",
        });
        await user.clear(cap);
        await user.type(cap, "3");

        rerender(after);

        const round = screen.getByRole("region", {
          name: "Incomplete benchmark round",
        });
        expect(
          within(round).getByRole("group", {
            name: "Confirm round completion",
          }),
        ).toBeInTheDocument();
        expect(
          within(round).getByRole("spinbutton", { name: "Tasks at a time" }),
        ).toHaveValue(3);
        expect(round).toHaveTextContent("2/4 tasks complete · 2 remaining");
        await user.click(within(round).getByRole("button", { name: "Cancel" }));
        expect(
          screen.getByRole("region", { name: "Incomplete benchmark round" }),
        ).toHaveTextContent("3/4 tasks complete · 1 remaining");
      },
    );

    it(
      "keeps a launch's status and run link when a re-read puts another round first mid-launch",
      /** The launch request returns after the re-read, and its result still shows. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 2,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:row-launching",
              selection: { mode: "subset", task_ids: [TASK, "t2"] },
            },
          ],
        });
        let accept!: (group: runGroupsApi.RunGroup) => void;
        const submit = vi
          .spyOn(runGroupsApi, "submitRunGroupBody")
          .mockImplementation(
            /** Hold the launch open until the test answers it. */
            () =>
              new Promise(
                /** Record the launch's resolver. */ (resolve) => {
                  accept = resolve;
                },
              ),
          );
        const { before, after } = reorderedRows();
        const { rerender } = mount(before);
        await user.click(
          screen.getByRole("button", { name: "Complete this round (2 tasks)" }),
        );
        await user.click(
          await screen.findByRole("button", { name: "Launch 2 tasks" }),
        );
        await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));

        rerender(after);
        await act(async () =>
          accept({
            groupId: "11111111-1111-4111-8111-111111111111",
          } as runGroupsApi.RunGroup),
        );

        const round = screen.getByRole("region", {
          name: "Incomplete benchmark round",
        });
        expect(within(round).getByRole("status")).toHaveTextContent(
          "Launched 2 re-runs for this round.",
        );
        expect(
          within(round).getByRole("link", { name: "Open run group" }),
        ).toHaveAttribute(
          "href",
          "/benchmarks/custom/bm-1?view=runs&group=11111111-1111-4111-8111-111111111111",
        );
        await user.click(within(round).getByRole("button", { name: "Done" }));
        expect(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        ).toBeInTheDocument();
      },
    );

    it(
      "keeps an open confirm when a re-read finds its round complete",
      /** The held copy stays until Cancel once the row moves past its round. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 2,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:row-completed",
              selection: { mode: "subset", task_ids: [TASK, "t2"] },
            },
          ],
        });
        const { rerender } = mount(
          incompleteRowRounds(
            [row({ covered_tasks: 2 })],
            (_row, roundNumber) => standard(roundNumber),
          ),
        );
        await user.click(
          screen.getByRole("button", { name: "Complete this round (2 tasks)" }),
        );
        await screen.findByRole("group", { name: "Confirm round completion" });

        // Round 1 is complete, so the row's one incomplete round is now round 2.
        const moved = row({
          completed_rounds: 1,
          covered_tasks: 4,
          next_round_covered_tasks: 3,
        });
        rerender(
          incompleteRowRounds([moved], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        const round = screen.getByRole("region", {
          name: "Incomplete benchmark round",
        });
        expect(
          within(round).getByRole("group", {
            name: "Confirm round completion",
          }),
        ).toBeInTheDocument();
        expect(round).toHaveTextContent("2/4 tasks complete · 2 remaining");
        await user.click(within(round).getByRole("button", { name: "Cancel" }));
        expect(
          screen.getByRole("region", { name: "Incomplete benchmark round" }),
        ).toHaveTextContent("3/4 tasks complete · 1 remaining");
      },
    );

    it(
      "offers the new first incomplete round on Next when live scoring completes a held round",
      /** Advancing past a completed held round at index 0 must not skip the round that shifted into index 0. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 2,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:row-next",
              selection: { mode: "subset", task_ids: [TASK, "t2"] },
            },
          ],
        });
        const round1 = row({ covered_tasks: 2 });
        const round2 = row({
          completed_rounds: 1,
          covered_tasks: 4,
          next_round_covered_tasks: 1,
        });
        const round3 = row({
          completed_rounds: 2,
          covered_tasks: 8,
          next_round_covered_tasks: 0,
        });
        const { rerender } = mount(
          incompleteRowRounds([round1, round2, round3], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        await user.click(
          screen.getByRole("button", { name: "Complete this round (2 tasks)" }),
        );
        await screen.findByRole("group", { name: "Confirm round completion" });

        // Round 1 completes, leaving round 2 at index 0 and round 3 at index 1.
        const completed1 = row({
          completed_rounds: 1,
          covered_tasks: 4,
          next_round_covered_tasks: 1,
        });
        rerender(
          incompleteRowRounds([completed1, round3], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        await user.click(
          screen.getByRole("button", { name: "Next incomplete round" }),
        );

        const round = screen.getByRole("region", {
          name: "Incomplete benchmark round",
        });
        expect(round).toHaveTextContent("1/4 tasks complete · 3 remaining");
        expect(
          within(round).queryByRole("group", {
            name: "Confirm round completion",
          }),
        ).not.toBeInTheDocument();
      },
    );

    it(
      "releases a completed held round onto its vacated index when Cancel runs",
      /** Releasing a held round that completed at index 1 must show the round now at index 1 instead of resetting to 0. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 2,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:row-vacated",
              selection: { mode: "subset", task_ids: [TASK, "t2"] },
            },
          ],
        });
        const round1 = row({ covered_tasks: 3 });
        const round2 = row({
          completed_rounds: 1,
          covered_tasks: 4,
          next_round_covered_tasks: 2,
        });
        const round3 = row({
          completed_rounds: 2,
          covered_tasks: 8,
          next_round_covered_tasks: 1,
        });
        const { rerender } = mount(
          incompleteRowRounds([round1, round2, round3], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        await user.click(
          screen.getByRole("button", { name: "Next incomplete round" }),
        );
        expect(
          screen.getByRole("region", { name: "Incomplete benchmark round" }),
        ).toHaveTextContent("2/4 tasks complete · 2 remaining");
        await user.click(
          screen.getByRole("button", { name: "Complete this round (2 tasks)" }),
        );
        await screen.findByRole("group", { name: "Confirm round completion" });

        // Round 2 at index 1 completes, leaving round 1 at index 0 and round 3 at index 1.
        const completed2 = row({
          completed_rounds: 2,
          covered_tasks: 8,
          next_round_covered_tasks: 1,
        });
        rerender(
          incompleteRowRounds([round1, completed2], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        await user.click(screen.getByRole("button", { name: "Cancel" }));

        expect(
          screen.getByRole("region", { name: "Incomplete benchmark round" }),
        ).toHaveTextContent("1/4 tasks complete · 3 remaining");
      },
    );

    it(
      "keeps index 0 when Previous runs after a held round completes at index 1",
      /** Clicking Previous on a held row round that completed at index 1 must keep index 0 instead of letting unmount cleanup restore index 1. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 2,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:row-prev",
              selection: { mode: "subset", task_ids: [TASK, "t2"] },
            },
          ],
        });
        const round1 = row({ covered_tasks: 3 });
        const round2 = row({
          completed_rounds: 1,
          covered_tasks: 4,
          next_round_covered_tasks: 2,
        });
        const round3 = row({
          completed_rounds: 2,
          covered_tasks: 8,
          next_round_covered_tasks: 1,
        });
        const { rerender } = mount(
          incompleteRowRounds([round1, round2, round3], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        await user.click(
          screen.getByRole("button", { name: "Next incomplete round" }),
        );
        await user.click(
          screen.getByRole("button", { name: "Complete this round (2 tasks)" }),
        );
        await screen.findByRole("group", { name: "Confirm round completion" });

        // Round 2 at index 1 completes, leaving round 1 at index 0 and round 3 at index 1.
        const completed2 = row({
          completed_rounds: 2,
          covered_tasks: 8,
          next_round_covered_tasks: 1,
        });
        rerender(
          incompleteRowRounds([round1, completed2], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        await user.click(
          screen.getByRole("button", { name: "Previous incomplete round" }),
        );

        const round = screen.getByRole("region", {
          name: "Incomplete benchmark round",
        });
        expect(round).toHaveTextContent("3/4 tasks complete · 1 remaining");
        expect(
          within(round).queryByRole("group", {
            name: "Confirm round completion",
          }),
        ).not.toBeInTheDocument();
      },
    );

    it(
      "releases a held round when the viewer pages to another round",
      /** Paging away from an open confirm shows the picked round with no confirm. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:row-paged",
              selection: { mode: "subset", task_ids: [TASK] },
            },
          ],
        });
        mount(reorderedRows().after);
        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        await screen.findByRole("group", { name: "Confirm round completion" });

        await user.click(
          screen.getByRole("button", { name: "Next incomplete round" }),
        );

        const round = screen.getByRole("region", {
          name: "Incomplete benchmark round",
        });
        expect(round).toHaveTextContent("2/4 tasks complete · 2 remaining");
        expect(
          within(round).getByRole("button", {
            name: "Complete this round (2 tasks)",
          }),
        ).toBeInTheDocument();
        expect(
          within(round).queryByRole("group", {
            name: "Confirm round completion",
          }),
        ).not.toBeInTheDocument();
      },
    );

    it(
      "keeps an exact round's one CLI version without a choice",
      /** An exact setup keeps its CLI, so the confirm shows no select. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          requests: [{}],
          regrades: [],
          harnessVersions: ["0.155.0"],
          harnessVersion: "0.155.0",
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );

        await screen.findByRole("group", { name: "Confirm round completion" });
        expect(
          screen.queryByRole("combobox", { name: "CLI version" }),
        ).not.toBeInTheDocument();
      },
    );

    it(
      "offers the caller's keys and sign-ins for the agent and re-plans on the pick",
      /** The agent's credential is not the round's identity, so any offered one fills it. */ async () => {
        const user = userEvent.setup();
        const KEY = "22222222-2222-4222-8222-222222222222";
        const SIGN_IN = "33333333-3333-4333-8333-333333333333";
        const request = {
          idempotency_key: "complete-round:agent",
          selection: { mode: "subset", task_ids: [TASK] },
        };
        const plan = vi
          .spyOn(datasetApi, "fetchRoundCompletion")
          .mockImplementation(
            async (_target, _judge, _version, credential) => ({
              kind: "ready",
              missingTaskCount: 1,
              requests: [
                { ...request, run: { credential_id: credential ?? KEY } },
              ],
              regrades: [],
              harnessVersions: ["0.155.0"],
              harnessVersion: "0.155.0",
              agentCredentials: [
                {
                  id: KEY,
                  label: "work_key",
                  provider: "anthropic",
                  kind: "api_key",
                },
                {
                  id: SIGN_IN,
                  label: "second_account",
                  provider: "anthropic",
                  kind: "oauth_subscription",
                },
              ],
            }),
          );
        const submit = vi
          .spyOn(runGroupsApi, "submitRunGroupBody")
          .mockResolvedValue({
            groupId: "11111111-1111-4111-8111-111111111111",
          } as runGroupsApi.RunGroup);
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Confirm round completion",
        });
        const picker = within(confirm).getByRole("combobox", {
          name: "Agent credential",
        });
        expect(picker).toHaveValue(KEY);
        expect(
          within(picker).getByRole("option", {
            name: "second_account (anthropic · OAuth subscription)",
          }),
        ).toBeInTheDocument();
        await user.selectOptions(picker, SIGN_IN);

        await waitFor(() =>
          expect(plan).toHaveBeenLastCalledWith(
            standard(1),
            null,
            null,
            SIGN_IN,
          ),
        );
        await waitFor(() => expect(picker).toHaveValue(SIGN_IN));
        await user.click(
          within(confirm).getByRole("button", { name: "Launch 1 task" }),
        );
        await waitFor(() =>
          expect(submit).toHaveBeenCalledWith({
            ...request,
            run: { credential_id: SIGN_IN },
          }),
        );
      },
    );

    it(
      "shows no agent credential choice when the plan offers one or none",
      /** A sole credential, or platform funding, has nothing to pick. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          requests: [{}],
          regrades: [],
          harnessVersions: ["0.155.0"],
          harnessVersion: "0.155.0",
          agentCredentials: [
            {
              id: "k",
              label: "only_key",
              provider: "anthropic",
              kind: "api_key",
            },
          ],
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );

        await screen.findByRole("group", { name: "Confirm round completion" });
        expect(
          screen.queryByRole("combobox", { name: "Agent credential" }),
        ).not.toBeInTheDocument();
      },
    );

    it(
      "reads the missing tasks when the list opens, and names a round no longer offered",
      /** A panel at rest reads nothing; opening the list reads `round-gap`. */ async () => {
        const user = userEvent.setup();
        const gap = vi.spyOn(datasetApi, "fetchRoundGap").mockResolvedValue({
          refused:
            "this round is complete or no longer offered; refresh the leaderboard",
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(screen.getByText("1 missing task"));

        expect(await screen.findByRole("alert")).toHaveTextContent(
          "refresh the leaderboard",
        );
        expect(gap).toHaveBeenCalledWith(standard(1), 0);
      },
    );

    it(
      "pages between incomplete rounds and heads a model group's with its name",
      /** The pager walks the rounds; a group's round is headed with its name. */ async () => {
        const user = userEvent.setup();
        const rounds = incompleteRowRounds(
          [row({ covered_tasks: 3 }), row({ covered_tasks: 2 })],
          (_row, roundNumber) => standard(roundNumber),
          () => "Mini high",
        );
        mount(
          rounds.map((round, index) => ({
            ...round,
            key: `${round.key}:${index}`,
          })),
        );

        expect(
          screen.getByRole("heading", {
            name: "Closest incomplete round · Mini high",
          }),
        ).toBeInTheDocument();
        await user.click(
          screen.getByRole("button", { name: "Next incomplete round" }),
        );

        expect(
          screen.getByRole("heading", { name: "Incomplete round · Mini high" }),
        ).toBeInTheDocument();
        expect(
          screen.getByText("2/4 tasks complete · 2 remaining"),
        ).toBeInTheDocument();
        expect(
          screen.getByText("2 of 2 incomplete rounds"),
        ).toBeInTheDocument();
      },
    );

    it(
      "renders its action and missing-task list without a duplicate React key",
      /** Browser walk 2026-11-03: the action and the list shared one key. */ () => {
        const errors = vi.spyOn(console, "error").mockImplementation(() => {});
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
      },
    );

    it(
      "drops a refused CLI-version pick, so the next plan asks for the round's default",
      /** A pick the server refused would refuse every later plan. */ async () => {
        const user = userEvent.setup();
        const plan = vi
          .spyOn(datasetApi, "fetchRoundCompletion")
          .mockImplementation(async (_target, _judge, version) =>
            version === "0.156.1"
              ? {
                  kind: "refused",
                  reason:
                    "codex 0.156.1 is not a version this group admits (0.155.0)",
                  judgeReplaceable: false,
                }
              : {
                  kind: "ready",
                  missingTaskCount: 1,
                  requests: [{}],
                  regrades: [],
                  harnessVersions: ["0.156.1", "0.155.0"],
                  harnessVersion: "0.155.0",
                },
          );
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        await user.selectOptions(
          await screen.findByRole("combobox", { name: "CLI version" }),
          "0.156.1",
        );
        expect(await screen.findByRole("alert")).toHaveTextContent(
          "not a version this group admits",
        );
        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );

        await screen.findByRole("group", { name: "Confirm round completion" });
        expect(plan).toHaveBeenLastCalledWith(standard(1), null, null, null);
      },
    );

    it(
      "keeps a picked CLI version when only the round's judge route refuses it",
      /** Review 1444: a judge-route refusal says nothing about the version, so the pick stays. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(clientApi, "fetchJudgeCatalog").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchCredentials").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchEndpoints").mockResolvedValue([]);
        const plan = vi
          .spyOn(datasetApi, "fetchRoundCompletion")
          .mockImplementation(async (_target, judge, version) =>
            version === "0.156.1" && judge === null
              ? {
                  kind: "refused",
                  reason: "this round's judge needs your own openai credential",
                  judgeReplaceable: true,
                }
              : {
                  kind: "ready",
                  missingTaskCount: 1,
                  requests: [{}],
                  regrades: [],
                  harnessVersions: ["0.156.1", "0.155.0"],
                  harnessVersion: version ?? "0.155.0",
                },
          );
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        await user.selectOptions(
          await screen.findByRole("combobox", { name: "CLI version" }),
          "0.156.1",
        );
        await screen.findByText(/or choose another judge\.$/);
        await user.click(
          screen.getByRole("radio", { name: "Choose another judge" }),
        );
        await user.click(
          screen.getByRole("radio", { name: /^Keep the round's judge/ }),
        );

        await waitFor(() =>
          expect(plan).toHaveBeenLastCalledWith(
            standard(1),
            null,
            "0.156.1",
            null,
          ),
        );
      },
    );

    it(
      "starts a new plan from the default version after a launch refuses the pick",
      /** Review 1444: a version the group stopped admitting must not stick. */ async () => {
        const user = userEvent.setup();
        let picked = 0;
        const plan = vi
          .spyOn(datasetApi, "fetchRoundCompletion")
          .mockImplementation(async (_target, _judge, version) =>
            version === "0.156.1" && (picked += 1) > 1
              ? {
                  kind: "refused",
                  reason: "0.156.1 is not a version this group admits",
                  judgeReplaceable: false,
                }
              : {
                  kind: "ready",
                  missingTaskCount: 1,
                  requests: [{}],
                  regrades: [],
                  harnessVersions: ["0.156.1", "0.155.0"],
                  harnessVersion: version ?? "0.155.0",
                },
          );
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        await user.selectOptions(
          await screen.findByRole("combobox", { name: "CLI version" }),
          "0.156.1",
        );
        await user.click(
          await screen.findByRole("button", { name: "Launch 1 task" }),
        );
        await screen.findByText("0.156.1 is not a version this group admits");
        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );

        await waitFor(() =>
          expect(plan).toHaveBeenLastCalledWith(standard(1), null, null, null),
        );
        expect(
          await screen.findByRole("combobox", { name: "CLI version" }),
        ).toHaveValue("0.155.0");
      },
    );

    it(
      "keeps only the newest re-plan when an older one answers last",
      /** Review 1444: a late answer must not replace the confirm the caller sees. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(clientApi, "fetchJudgeCatalog").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchCredentials").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchEndpoints").mockResolvedValue([]);
        const answers: Array<(completion: RoundCompletion) => void> = [];
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
          /** Hold each plan read open until the test answers it. */
          () =>
            new Promise(
              /** Record this read's resolver. */ (resolve) =>
                answers.push(resolve),
            ),
        );
        const ready: RoundCompletion = {
          kind: "ready",
          missingTaskCount: 1,
          requests: [{}],
          regrades: [],
        };
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        /** Leave the round's judge and pick it again, which re-plans. */
        const replan = async () => {
          await user.click(
            screen.getByRole("radio", { name: "Choose another judge" }),
          );
          await user.click(
            screen.getByRole("radio", { name: /^Keep the round's judge/ }),
          );
        };

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        await act(async () => answers[0]!(ready));
        await replan();
        await replan();
        await act(async () => answers[2]!(ready));
        await act(async () =>
          answers[1]!({
            kind: "refused",
            reason: "stale refusal",
            judgeReplaceable: false,
          }),
        );

        expect(screen.queryByText("stale refusal")).not.toBeInTheDocument();
        expect(
          screen.getByRole("button", { name: "Launch 1 task" }),
        ).toBeEnabled();
      },
    );

    it(
      "stays closed when a re-plan answers after Cancel",
      /** Review 1444: a pending re-plan must not reopen a confirm the caller closed. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(clientApi, "fetchJudgeCatalog").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchCredentials").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchEndpoints").mockResolvedValue([]);
        const answers: Array<(completion: RoundCompletion) => void> = [];
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
          /** Hold each plan read open until the test answers it. */
          () =>
            new Promise(
              /** Record this read's resolver. */ (resolve) =>
                answers.push(resolve),
            ),
        );
        const ready: RoundCompletion = {
          kind: "ready",
          missingTaskCount: 1,
          requests: [{}],
          regrades: [],
        };
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        await act(async () => answers[0]!(ready));
        await user.click(
          screen.getByRole("radio", { name: "Choose another judge" }),
        );
        await user.click(
          screen.getByRole("radio", { name: /^Keep the round's judge/ }),
        );
        await user.click(screen.getByRole("button", { name: "Cancel" }));
        await act(async () => answers[1]!(ready));

        expect(
          screen.queryByRole("group", { name: "Confirm round completion" }),
        ).not.toBeInTheDocument();
      },
    );

    it(
      "keeps a cap typed while a re-plan is still answering",
      /** Review 1444: the late answer must not prefill over the caller's edit. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(clientApi, "fetchJudgeCatalog").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchCredentials").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchEndpoints").mockResolvedValue([]);
        const answers: Array<(completion: RoundCompletion) => void> = [];
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
          /** Hold each plan read open until the test answers it. */
          () =>
            new Promise(
              /** Record this read's resolver. */ (resolve) =>
                answers.push(resolve),
            ),
        );
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        await act(async () =>
          answers[0]!({
            kind: "ready",
            missingTaskCount: 1,
            requests: [{}],
            regrades: [],
          }),
        );
        await user.click(
          screen.getByRole("radio", { name: "Choose another judge" }),
        );
        await user.click(
          screen.getByRole("radio", { name: /^Keep the round's judge/ }),
        );
        const cap = screen.getByRole("spinbutton", { name: "Tasks at a time" });
        await user.type(cap, "5");
        await act(async () =>
          answers[1]!({
            kind: "ready",
            missingTaskCount: 1,
            requests: [{ run: { max_concurrency: 2 } }],
            regrades: [],
          }),
        );

        expect(cap).toHaveValue(5);
      },
    );

    it(
      "refreshes an untouched cap from each re-plan and keeps one the caller typed",
      /** Review 1444: a judge's subscription cap must not post as `null`. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(clientApi, "fetchJudgeCatalog").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchCredentials").mockResolvedValue([]);
        vi.spyOn(clientApi, "fetchEndpoints").mockResolvedValue([]);
        let calls = 0;
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
          async () => ({
            kind: "ready",
            missingTaskCount: 1,
            regrades: [],
            requests: [
              { run: (calls += 1) === 1 ? {} : { max_concurrency: 2 } },
            ],
          }),
        );
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        /** Leave the round's judge and pick it again, which re-plans. */
        const replan = async () => {
          await user.click(
            screen.getByRole("radio", { name: "Choose another judge" }),
          );
          await user.click(
            screen.getByRole("radio", { name: /^Keep the round's judge/ }),
          );
        };

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        const cap = await screen.findByRole("spinbutton", {
          name: "Tasks at a time",
        });
        expect(cap).toHaveValue(null);
        await replan();
        await waitFor(() => expect(cap).toHaveValue(2));
        await user.clear(cap);
        await user.type(cap, "5");
        await replan();
        await waitFor(() => expect(calls).toBe(3));
        expect(cap).toHaveValue(5);
      },
    );

    it(
      "refreshes an untouched cap when Launch finds the round changed",
      /** Review 1444: the stale blank cap must not post as an override of the new plan's cap. */ async () => {
        const user = userEvent.setup();
        let calls = 0;
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
          async () => ({
            kind: "ready",
            missingTaskCount: 1,
            regrades: [],
            requests: [
              { run: (calls += 1) === 1 ? {} : { max_concurrency: 2 } },
            ],
          }),
        );
        const submit = vi
          .spyOn(runGroupsApi, "submitRunGroupBody")
          .mockResolvedValue({
            groupId: "11111111-1111-4111-8111-111111111111",
          } as runGroupsApi.RunGroup);
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );
        const cap = await screen.findByRole("spinbutton", {
          name: "Tasks at a time",
        });
        expect(cap).toHaveValue(null);
        await user.click(screen.getByRole("button", { name: "Launch 1 task" }));
        const changed = await screen.findByRole("group", {
          name: "Confirm round completion",
        });
        expect(changed).toHaveTextContent(
          "The round changed since you opened this.",
        );
        expect(
          within(changed).getByRole("spinbutton", { name: "Tasks at a time" }),
        ).toHaveValue(2);
        await user.click(
          within(changed).getByRole("button", { name: "Launch 1 task" }),
        );

        await waitFor(() =>
          expect(submit).toHaveBeenCalledWith({ run: { max_concurrency: 2 } }),
        );
      },
    );

    it(
      "reads an open missing-task list once while the page re-renders the same round",
      /** The page rebuilds the target each render; reading by its value keeps one read. */ async () => {
        const user = userEvent.setup();
        const gap = vi
          .spyOn(datasetApi, "fetchRoundGap")
          .mockResolvedValue({ refused: "no longer offered" });
        /** A fresh rounds array for the same row, as each page render builds one. */
        const build = () =>
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          );
        const { rerender } = mount(build());

        await user.click(screen.getByText("1 missing task"));
        await screen.findByRole("alert");
        rerender(build());
        rerender(build());

        await waitFor(() => expect(gap).toHaveBeenCalledTimes(1));
        expect(screen.getByRole("alert")).toHaveTextContent(
          "no longer offered",
        );
      },
    );

    it(
      "converts a published benchmark's round into a campaign on the round's own run",
      /** The start posts the plan's run unchanged, names the round, and lands on the campaign. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          harness_versions: { codex: "0.155.0" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
          missingTasks: [{ taskId: TASK, name: "task-1", taskVersion: 1 }],
        });
        const launch = vi
          .spyOn(campaignsApi, "launchCampaignRange")
          .mockResolvedValue({ campaignId: "camp-1", claimed: 1 });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(
          within(confirm).getByRole("spinbutton", { name: "Tasks to pledge" }),
        ).toHaveValue(1);
        // Issue 1797: Run immediately is a button in Start campaign's row, not a checkbox above it.
        const runNow = within(confirm).getByRole("button", {
          name: "Run immediately",
          pressed: false,
        });
        expect(runNow.parentElement).toBe(
          within(confirm).getByRole("button", { name: "Start campaign" })
            .parentElement,
        );
        expect(
          within(confirm).queryByRole("checkbox", { name: "Run immediately" }),
        ).not.toBeInTheDocument();
        expect(confirm).not.toHaveTextContent(
          /are public to|your own API key or sign-in|Pledged tasks wait|Starts a campaign on this round's setup/,
        );
        await user.click(runNow);
        expect(runNow).toHaveAttribute("aria-pressed", "true");
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );

        await waitFor(() =>
          expect(push).toHaveBeenCalledWith("/campaigns/camp-1"),
        );
        expect(launch).toHaveBeenCalledWith({
          target: { source: { kind: "custom", id: "bm-1" } },
          fromOrdinal: 0,
          toOrdinal: 0,
          maxTasks: 1,
          round: standard(1),
          idempotencyKey: expect.stringMatching(/^convert:/),
          run: { wire: run },
          runImmediately: true,
        });
      },
    );

    it(
      "converts a round that waits for every pledge when Run immediately is pressed twice",
      /** A converter can undo an accidental press before starting. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          harness_versions: { codex: "0.155.0" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
          missingTasks: [{ taskId: TASK, name: "task-1", taskVersion: 1 }],
        });
        const launch = vi
          .spyOn(campaignsApi, "launchCampaignRange")
          .mockResolvedValue({ campaignId: "camp-1", claimed: 1 });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        const runNow = within(confirm).getByRole("button", {
          name: "Run immediately",
          pressed: false,
        });
        await user.click(runNow);
        await user.click(runNow);
        expect(runNow).toHaveAttribute("aria-pressed", "false");
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );

        await waitFor(() => expect(launch).toHaveBeenCalled());
        expect(launch.mock.calls[0]?.[0]).not.toHaveProperty("runImmediately");
      },
    );

    it(
      "holds the start while the picked credential's models are being listed",
      /** 2026-11-11: a new key's first press was refused; the read at pick time asks for the list. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          harness_versions: { codex: "0.155.0" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          harnessVersion: "0.155.0",
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
        });
        const models = vi
          .spyOn(clientApi, "fetchAgentModels")
          .mockImplementation(async (name, _signal, version) =>
            rosterRow(name, version, "cred-1"),
          );
        const launch = vi
          .spyOn(campaignsApi, "launchCampaignRange")
          .mockResolvedValue({ campaignId: "camp-1", claimed: 1 });
        const { client } = mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(
          await within(confirm).findByText(
            /models for this credential are being listed/,
          ),
        ).toHaveAttribute("role", "status");
        // A round reads the trial roster (no plugin picks) and names its sign-in's list (#1784).
        expect(models).toHaveBeenCalledWith(
          CONFIGURATION.harness,
          expect.anything(),
          "0.155.0",
          false,
          ["cred-1"],
        );
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();

        // The stored listing's live event re-reads the row; here the cache is re-read by hand.
        models.mockImplementation(async (name, _signal, version) =>
          rosterRow(name, version),
        );
        await act(() => client.invalidateQueries());

        await waitFor(() =>
          expect(
            within(confirm).getByRole("button", { name: "Start campaign" }),
          ).toBeEnabled(),
        );
        expect(within(confirm).queryByRole("status")).not.toBeInTheDocument();
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );
        await waitFor(() => expect(launch).toHaveBeenCalled());
      },
    );

    it(
      "releases the start once the listing wait has run out",
      /** Review 2026-11-12: nothing re-reads a stalled wait, so holding it would lock the confirm. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          harness_versions: { codex: "0.155.0" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          harnessVersion: "0.155.0",
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
        });
        vi.spyOn(clientApi, "fetchAgentModels").mockImplementation(
          async (name, _signal, version) => rosterRow(name, version, "cred-1"),
        );
        const { client } = mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(
          await within(confirm).findByText(/are being listed/),
        ).toBeVisible();
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();

        // A re-read past the deadline still says listing: the wait is stalled.
        const later = Date.now() + 60 * 60_000;
        vi.spyOn(Date, "now").mockReturnValue(later);
        await act(() => client.invalidateQueries());

        await waitFor(() =>
          expect(within(confirm).getByRole("status")).toHaveTextContent(
            "The main VM has not listed this credential's codex models yet.",
          ),
        );
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeEnabled();
      },
    );

    it(
      "reads the roster again each time the confirm opens",
      /** A row cached before the key was added says nothing about that key. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          harness_versions: { codex: "0.155.0" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          harnessVersion: "0.155.0",
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
        });
        const models = vi.spyOn(clientApi, "fetchAgentModels");
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const first = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        await waitFor(() =>
          expect(
            within(first).getByRole("button", { name: "Start campaign" }),
          ).toBeEnabled(),
        );
        await user.click(within(first).getByRole("button", { name: "Cancel" }));

        models.mockImplementation(async (name, _signal, version) =>
          rosterRow(name, version, "cred-1"),
        );
        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });

        expect(
          await within(confirm).findByText(/are being listed/),
        ).toBeVisible();
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();
      },
    );

    it(
      "holds nothing for a credential the roster row does not carry",
      /** A row answers for the credentials it offers; another one's listing says nothing about the pick. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-9",
          harness_versions: { codex: "0.155.0" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          harnessVersion: "0.155.0",
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
        });
        const listing = {
          choices: [],
          userListed: true,
          freshness: "unavailable",
          reason: "listing",
        };
        vi.spyOn(clientApi, "fetchAgentModels").mockImplementation(
          async (name, _signal, version) =>
            ({
              ...rosterRow(name, version, "cred-1"),
              modelCatalog: listing,
            }) as unknown as AgentRosterEntry,
        );
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });

        await waitFor(() =>
          expect(
            within(confirm).getByRole("button", { name: "Start campaign" }),
          ).toBeEnabled(),
        );
        expect(within(confirm).queryByRole("status")).not.toBeInTheDocument();
      },
    );

    it(
      "releases the start when the roster read fails",
      /** The launch's own check then admits or refuses the press. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          harness_versions: { codex: "0.155.0" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          harnessVersion: "0.155.0",
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
        });
        vi.spyOn(clientApi, "fetchAgentModels").mockRejectedValue(
          new Error("roster unavailable"),
        );
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });

        await waitFor(() =>
          expect(
            within(confirm).getByRole("button", { name: "Start campaign" }),
          ).toBeEnabled(),
        );
        expect(within(confirm).queryByRole("status")).not.toBeInTheDocument();
      },
    );

    it(
      "lets a converted round's start set how many tasks run at a time",
      /** The field opens on the plan's cap, and a changed one posts in the run. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          max_concurrency: 2,
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
          missingTasks: [{ taskId: TASK, name: "task-1", taskVersion: 1 }],
        });
        const launch = vi
          .spyOn(campaignsApi, "launchCampaignRange")
          .mockResolvedValue({ campaignId: "camp-1", claimed: 1 });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        const cap = within(confirm).getByRole("spinbutton", {
          name: "Tasks at a time",
        });
        expect(cap).toHaveValue(2);
        await user.clear(cap);
        await user.type(cap, "0");
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();
        await user.clear(cap);
        await user.type(cap, "8");
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );

        await waitFor(() => expect(launch).toHaveBeenCalled());
        expect(launch.mock.calls[0]![0].run).toEqual({
          wire: { ...run, max_concurrency: 8 },
        });
      },
    );

    it(
      "starts a converted round with no cap when its field is cleared",
      /** Blank means every task at once, posted as null over the plan's cap. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          max_concurrency: 2,
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [
            {
              idempotency_key: "complete-round:private",
              selection: { mode: "subset", task_ids: [TASK] },
              run,
            },
          ],
          missingTasks: [{ taskId: TASK, name: "task-1", taskVersion: 1 }],
        });
        const launch = vi
          .spyOn(campaignsApi, "launchCampaignRange")
          .mockResolvedValue({ campaignId: "camp-1", claimed: 1 });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        await user.clear(
          within(confirm).getByRole("spinbutton", { name: "Tasks at a time" }),
        );
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );

        await waitFor(() => expect(launch).toHaveBeenCalled());
        expect(launch.mock.calls[0]![0].run).toEqual({
          wire: { ...run, max_concurrency: null },
        });
      },
    );

    it(
      "pledges at most one launch, which the server fills with the round's own missing tasks",
      /** Ordinals cannot name a saved comparison's missing tasks, so a convert is one start. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 600,
          regrades: [],
          requests: [{ run: { credential_id: "cred-1" } }],
        });
        const launch = vi
          .spyOn(campaignsApi, "launchCampaignRange")
          .mockResolvedValue({ campaignId: "camp-1", claimed: 500 });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        const pledge = within(confirm).getByRole("spinbutton", {
          name: "Tasks to pledge",
        });
        expect(pledge).toHaveValue(500);
        await user.clear(pledge);
        await user.type(pledge, "501");
        expect(
          within(confirm).getByText("Enter a whole number from 1 to 500."),
        ).toBeInTheDocument();
        await user.clear(pledge);
        await user.type(pledge, "500");
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );

        await waitFor(() => expect(launch).toHaveBeenCalledTimes(1));
        expect(launch).toHaveBeenCalledWith(
          expect.objectContaining({
            fromOrdinal: 0,
            toOrdinal: 499,
            maxTasks: 500,
          }),
        );
      },
    );

    it(
      "refreshes the campaigns list when a convert stops part-way, and links the campaign",
      /** The campaign exists after a part-way stop, so the list must show it. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [{ run: { credential_id: "cred-1" } }],
        });
        vi.spyOn(campaignsApi, "launchCampaignRange").mockRejectedValue(
          new campaignsApi.CampaignRangeError(
            "500 tasks claimed, then: refused",
            "camp-1",
            500,
          ),
        );
        const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );

        expect(
          await within(confirm).findByRole("link", { name: "Open campaign" }),
        ).toHaveAttribute("href", "/campaigns/camp-1");
        expect(within(confirm).getByRole("alert")).toHaveTextContent(
          "500 tasks claimed, then: refused",
        );
        expect(invalidate).toHaveBeenCalledWith({
          queryKey: ["campaigns", expect.any(String)],
        });
        expect(push).not.toHaveBeenCalled();
      },
    );

    it(
      "offers no convert while a campaign already holds some of the round",
      /** One round fills one campaign; the converter joins that one. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [{ run: { credential_id: "cred-1" } }],
          campaignId: "camp-1",
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(
          within(confirm).getByRole("link", { name: "Open campaign" }),
        ).toHaveAttribute("href", "/campaigns/camp-1");
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();
      },
    );

    it(
      "says a round planned on the owner's keys cannot become a campaign",
      /** A campaign pledge runs on the person's own key or sign-in. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [{ run: { agents: ["codex"], gateway: "litellm" } }],
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(within(confirm).getByRole("alert")).toHaveTextContent(
          CONVERT_OWN_ROUTE,
        );
        expect(within(confirm).getByRole("alert")).toHaveTextContent(
          "A round on the owner's keys cannot become a campaign",
        );
        expect(within(confirm).getByRole("alert")).not.toHaveTextContent(
          /platform/i,
        );
        // The plan replays the round's own route, so a key added in Settings changes nothing.
        expect(within(confirm).getByRole("alert")).not.toHaveTextContent(
          /Settings/,
        );
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();
      },
    );

    it(
      "says a round planned on a self-hosted model cannot become a campaign, without naming the owner's keys",
      /** A self-hosted model spends none of the owner's keys and no campaign runs on one. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [
            {
              run: {
                agents: ["codex"],
                gateway: "litellm",
                credential_id: null,
                targets: [
                  {
                    harness: "codex",
                    provider_model_id: "sh-a08ef901-unsloth-qwen3.8",
                  },
                ],
              },
            },
          ],
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(within(confirm).getByRole("alert")).toHaveTextContent(
          "A campaign cannot run on a self-hosted model.",
        );
        expect(within(confirm).getByRole("alert")).not.toHaveTextContent(
          /owner's keys|platform/i,
        );
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();
      },
    );

    it(
      "says a round a campaign already holds is joined, not converted",
      /** The refusal names the one campaign that fills the round. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [{ run: { credential_id: "cred-1" } }],
          campaignId: "camp-1",
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(within(confirm).getByRole("alert")).toHaveTextContent(
          "Join that campaign instead: one round fills one campaign.",
        );
      },
    );

    it(
      "says a round that only needs regrades is completed, not converted",
      /** A plan of regrades alone has no run for a campaign to claim. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          requests: [],
          regrades: [
            {
              taskId: "0d6f3c1e-9a2b-4c7d-8e5f-1a2b3c4d5e6f",
              trialId: "5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d",
            },
          ],
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(within(confirm).getByRole("alert")).toHaveTextContent(
          "Every missing task only needs a regrade, so complete this round instead.",
        );
        expect(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        ).toBeDisabled();
      },
    );

    it(
      "closes the convert sentence without naming a payer",
      /** A campaign pledge runs on the person's own route, so the sentence needs no payer. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [{ run: { credential_id: "cred-1" } }],
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        expect(confirm).toHaveTextContent(
          /The campaign locks the round's model \([^)]+\)\./,
        );
        expect(confirm).not.toHaveTextContent("on your own credential");
        expect(confirm).not.toHaveTextContent("on the owner's keys");
      },
    );

    it(
      "offers a conversion only where the page allows one, and on a Community model group but not a Library one",
      /** A Library model group's round is not converted. */ () => {
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );
        expect(
          screen.queryByRole("button", { name: "Convert to Campaign" }),
        ).not.toBeInTheDocument();
        cleanup();

        mount(
          incompleteRowRounds(
            [row()],
            (_row, roundNumber) => modelGroup("custom", roundNumber),
            () => "Group",
          ),
          true,
        );
        expect(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        ).toBeInTheDocument();
        cleanup();

        mount(
          incompleteRowRounds(
            [row()],
            (_row, roundNumber) => modelGroup("dataset", roundNumber),
            () => "Group",
          ),
          true,
        );
        expect(
          screen.queryByRole("button", { name: "Convert to Campaign" }),
        ).not.toBeInTheDocument();
      },
    );

    it(
      "converts a Community model group's round on its benchmark",
      /** The start names the group's round and the benchmark that owns it. */ async () => {
        const user = userEvent.setup();
        const run = {
          agents: ["codex"],
          credential_id: "cred-1",
          harness_versions: { codex: "0.156.1" },
        };
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [{ run }],
        });
        const launch = vi
          .spyOn(campaignsApi, "launchCampaignRange")
          .mockResolvedValue({ campaignId: "camp-1", claimed: 1 });
        mount(
          incompleteRowRounds(
            [row()],
            (_row, roundNumber) => modelGroup("custom", roundNumber),
            () => "Group",
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Convert to Campaign" }),
        );
        const confirm = await screen.findByRole("group", {
          name: "Convert round to campaign",
        });
        await user.click(
          within(confirm).getByRole("button", { name: "Start campaign" }),
        );

        await waitFor(() => expect(launch).toHaveBeenCalledTimes(1));
        expect(launch).toHaveBeenCalledWith(
          expect.objectContaining({
            target: { source: { kind: "custom", id: "bm-1" } },
            round: modelGroup("custom", 1),
            run: { wire: run },
          }),
        );
      },
    );

    it(
      "links a round a live campaign holds to that campaign",
      /** The refusal carries the campaign that fills the round. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "refused",
          reason:
            "a campaign holds these tasks; it fills the round when it ends",
          judgeReplaceable: false,
          campaignId: "camp-1",
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
          true,
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );

        expect(
          await screen.findByRole("link", { name: "Open campaign" }),
        ).toHaveAttribute("href", "/campaigns/camp-1");
      },
    );

    it(
      "links a plan that skips a live campaign's tasks to that campaign",
      /** The confirm says why fewer tasks are planned. */ async () => {
        const user = userEvent.setup();
        vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
          kind: "ready",
          missingTaskCount: 1,
          regrades: [],
          requests: [{}],
          campaignId: "camp-1",
        });
        mount(
          incompleteRowRounds([row()], (_row, roundNumber) =>
            standard(roundNumber),
          ),
        );

        await user.click(
          screen.getByRole("button", { name: "Complete this round (1 task)" }),
        );

        const confirm = await screen.findByRole("group", {
          name: "Confirm round completion",
        });
        expect(
          within(confirm).getByRole("link", { name: "Open campaign" }),
        ).toHaveAttribute("href", "/campaigns/camp-1");
      },
    );

    it(
      "shows nothing when no round is partly covered",
      /** A finished or untouched row offers no round. */ () => {
        mount(
          incompleteRowRounds(
            [row({ covered_tasks: 4 })],
            (_row, roundNumber) => standard(roundNumber),
          ),
        );

        expect(
          screen.queryByRole("region", { name: "Incomplete benchmark round" }),
        ).not.toBeInTheDocument();
      },
    );
  },
);

it(
  "keeps the picks a failed plan was sent with, for its retry alone",
  /** A 503 must not cost the person their judge, version or credential, but leaving the failed step drops them. */ async () => {
    const user = userEvent.setup();
    const KEY = "22222222-2222-4222-8222-222222222222";
    const SIGN_IN = "33333333-3333-4333-8333-333333333333";
    let failures = 0;
    const plan = vi
      .spyOn(datasetApi, "fetchRoundCompletion")
      .mockImplementation(async (_target, _judge, version, credential) => {
        if (failures === 1) {
          failures += 1;
          // The exact error the client raises for a 503 that carries no body.
          throw new clientApi.ApiRequestError(
            clientApi.requestErrorDetail(null, 503, "Run group"),
            503,
          );
        }
        return {
          kind: "ready",
          missingTaskCount: 1,
          requests: [
            {
              idempotency_key: "complete-round:kept",
              run: {
                harness_versions: { codex: version ?? "0.155.0" },
                credential_id: credential ?? KEY,
              },
            },
          ],
          regrades: [],
          harnessVersions: ["0.156.1", "0.155.0"],
          harnessVersion: version ?? "0.155.0",
          agentCredentials: [
            {
              id: KEY,
              label: "work_key",
              provider: "anthropic",
              kind: "api_key",
            },
            {
              id: SIGN_IN,
              label: "second_account",
              provider: "anthropic",
              kind: "oauth_subscription",
            },
          ],
          missingTasks: [{ taskId: TASK, name: "task-1", taskVersion: 1 }],
        };
      });
    mount(
      incompleteRowRounds([row()], (_row, roundNumber) =>
        standard(roundNumber),
      ),
    );

    await user.click(
      screen.getByRole("button", { name: "Complete this round (1 task)" }),
    );
    let confirm = await screen.findByRole("group", {
      name: "Confirm round completion",
    });
    await user.selectOptions(
      within(confirm).getByRole("combobox", { name: "Agent credential" }),
      SIGN_IN,
    );
    await waitFor(() =>
      expect(plan).toHaveBeenLastCalledWith(standard(1), null, null, SIGN_IN),
    );
    failures = 1;
    await user.selectOptions(
      within(confirm).getByRole("combobox", { name: "CLI version" }),
      "0.156.1",
    );

    // The re-plan answered a real 503: the alert shows and the retry keeps both picks.
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /503|failed|unavailable/i,
    );
    await user.click(
      screen.getByRole("button", { name: "Complete this round (1 task)" }),
    );
    await waitFor(() =>
      expect(plan).toHaveBeenLastCalledWith(
        standard(1),
        null,
        "0.156.1",
        SIGN_IN,
      ),
    );
    confirm = await screen.findByRole("group", {
      name: "Confirm round completion",
    });
    expect(
      within(confirm).getByRole("combobox", { name: "CLI version" }),
    ).toHaveValue("0.156.1");
    expect(
      within(confirm).getByRole("combobox", { name: "Agent credential" }),
    ).toHaveValue(SIGN_IN);

    // A second failure, then Done: leaving the failed step drops every pick, so the next
    // open plans on the round's defaults again.
    failures = 1;
    await user.selectOptions(
      within(confirm).getByRole("combobox", { name: "CLI version" }),
      "0.155.0",
    );
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Done" }));
    await user.click(
      screen.getByRole("button", { name: "Complete this round (1 task)" }),
    );
    await waitFor(() =>
      expect(plan).toHaveBeenLastCalledWith(standard(1), null, null, null),
    );
    confirm = await screen.findByRole("group", {
      name: "Confirm round completion",
    });
    expect(
      within(confirm).getByRole("combobox", { name: "CLI version" }),
    ).toHaveValue("0.155.0");
    expect(
      within(confirm).getByRole("combobox", { name: "Agent credential" }),
    ).toHaveValue(KEY);
  },
);
