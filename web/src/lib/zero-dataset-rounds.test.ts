import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchDatasetLeaderboard } from "@/data/dataset-client";
import type { Workflows } from "@/data/leaderboard-filters";
import { selectZeroRounds, zeroDatasetRoundsToPage } from "./zero-dataset-rounds";

// Produced by the API route and public_round; source command is recorded in the PR.
const fixture =
{
  "rest": {
    "items": [
      {
        "configuration": {
          "digest": "sha256:f5b0a8585ae50aaffb63b0b7bcfc94757c9c69d3d3423fededcece34a322124b",
          "model_provider": "openai",
          "model_name": "gpt-5",
          "model_quantization": null,
          "model_parameters": null,
          "model_load_settings": null,
          "harness": "codex",
          "harness_version": "0.100.0",
          "reasoning_effort": "high",
          "effective_reasoning_effort": "high",
          "agent_options": {},
          "judges": [
            {
              "backend": "openai",
              "model": "gpt-5",
              "effort": "high",
              "model_quantization": null,
              "trial_count": 4
            }
          ]
        },
        "contributors": [
          {
            "name": "Alice",
            "task_count": 4
          },
          {
            "name": "Imported",
            "task_count": 1
          }
        ],
        "round_number": 1,
        "score": 0.75,
        "completed_at": "2026-12-01T01:30:00Z",
        "task_count": 4,
        "retained_metrics": null,
        "cost_usd": 0.4,
        "cost_covered_tasks": 4,
        "runtime_seconds": 12.5,
        "runtime_covered_tasks": 4,
        "attempt_count": 4,
        "imported_task_count": 0,
        "older_version_task_count": 0,
        "round_id": null,
        "latest_analysis_id": null
      }
    ],
    "total": 1,
    "limit": 1,
    "offset": 0,
    "generated_at": null,
    "dataset_id": "11111111-1111-4111-8111-111111111111",
    "task_count": 4,
    "nearest_incomplete_round": {
      "configuration": {
        "digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
        "model_provider": "openai",
        "model_name": "gpt-5",
        "model_quantization": null,
        "model_parameters": null,
        "model_load_settings": null,
        "harness": "codex",
        "harness_version": "0.100.0",
        "reasoning_effort": "high",
        "effective_reasoning_effort": "high",
        "agent_options": {},
        "judges": [
          {
            "backend": "openai",
            "model": "gpt-5",
            "effort": "high",
            "model_quantization": null,
            "trial_count": 2,
            "credential_source": null,
            "credential_provider": null
          }
        ],
        "credential_source": "byo_api_key"
      },
      "contributors": [
        {
          "name": "Alice",
          "task_count": 2
        },
        {
          "name": "Imported",
          "task_count": 1
        }
      ],
      "round_number": 1,
      "round_key": {
        "config_digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
        "round_pool": "community",
        "round_number": 1
      },
      "covered_task_count": 2,
      "older_version_task_count": 0,
      "task_count": 4,
      "latest_completed_at": "2026-12-01T01:30:00Z",
      "score_so_far": 0.75,
      "missing_task_total": 2,
      "missing_task_limit": 1,
      "missing_task_offset": 1,
      "missing_tasks": [
        {
          "task_id": "22222222-2222-4222-8222-222222222222",
          "name": "bench/task-3",
          "task_version": 2
        }
      ]
    },
    "incomplete_round_total": 2,
    "incomplete_round_offset": 1,
    "scores_updating": false,
    "scores_stale": false,
    "building": false
  },
  "public": [
    {
      "configuration": {
        "digest": "sha256:f5b0a8585ae50aaffb63b0b7bcfc94757c9c69d3d3423fededcece34a322124b",
        "model_provider": "openai",
        "model_name": "gpt-5",
        "model_quantization": null,
        "model_parameters": null,
        "model_load_settings": null,
        "harness": "codex",
        "harness_version": "0.100.0",
        "reasoning_effort": "high",
        "effective_reasoning_effort": "high",
        "agent_options": {},
        "judges": [
          {
            "backend": "openai",
            "model": "gpt-5",
            "effort": "high",
            "model_quantization": null,
            "trial_count": 4
          }
        ]
      },
      "round_number": 1,
      "score": 0.75,
      "completed_at": "2026-12-01T01:30:00Z",
      "task_count": 4,
      "retained_metrics": null,
      "cost_usd": 0.4,
      "cost_covered_tasks": 4,
      "runtime_seconds": 12.5,
      "runtime_covered_tasks": 4,
      "attempt_count": 4,
      "imported_task_count": 0,
      "older_version_task_count": 0,
      "contributor_shares": [
        {
          "user_id": "user-1",
          "attributed": true,
          "task_count": 4
        },
        {
          "user_id": null,
          "attributed": false,
          "task_count": 1
        }
      ]
    },
    {
      "configuration": {
        "digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "model_provider": "openai",
        "model_name": "gpt-5",
        "model_quantization": null,
        "model_parameters": null,
        "model_load_settings": null,
        "harness": "codex",
        "harness_version": "0.100.0",
        "reasoning_effort": "high",
        "effective_reasoning_effort": "high",
        "agent_options": {},
        "judges": [
          {
            "backend": "openai",
            "model": "gpt-5",
            "effort": "high",
            "model_quantization": null,
            "trial_count": 3,
            "credential_source": null,
            "credential_provider": null
          }
        ],
        "credential_source": "byo_api_key"
      },
      "round_number": 1,
      "round_key": {
        "config_digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "round_pool": "community",
        "round_number": 1
      },
      "covered_task_count": 3,
      "older_version_task_count": 0,
      "task_count": 4,
      "latest_completed_at": "2026-12-01T01:30:00Z",
      "score_so_far": 0.75,
      "contributor_shares": [
        {
          "user_id": "user-1",
          "attributed": true,
          "task_count": 3
        },
        {
          "user_id": null,
          "attributed": false,
          "task_count": 1
        }
      ]
    },
    {
      "configuration": {
        "digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
        "model_provider": "openai",
        "model_name": "gpt-5",
        "model_quantization": null,
        "model_parameters": null,
        "model_load_settings": null,
        "harness": "codex",
        "harness_version": "0.100.0",
        "reasoning_effort": "high",
        "effective_reasoning_effort": "high",
        "agent_options": {},
        "judges": [
          {
            "backend": "openai",
            "model": "gpt-5",
            "effort": "high",
            "model_quantization": null,
            "trial_count": 2,
            "credential_source": null,
            "credential_provider": null
          }
        ],
        "credential_source": "byo_api_key"
      },
      "round_number": 1,
      "round_key": {
        "config_digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
        "round_pool": "community",
        "round_number": 1
      },
      "covered_task_count": 2,
      "older_version_task_count": 0,
      "task_count": 4,
      "latest_completed_at": "2026-12-01T01:30:00Z",
      "score_so_far": 0.75,
      "contributor_shares": [
        {
          "user_id": "user-1",
          "attributed": true,
          "task_count": 2
        },
        {
          "user_id": null,
          "attributed": false,
          "task_count": 1
        }
      ]
    }
  ]
}
;

const complete = { publicRow: fixture.public[0], roundId: null, completedRound: null };
const first = { publicRow: fixture.public[1], missingOrdinals: [0] };
const held = { publicRow: fixture.public[2], missingOrdinals: [1, 3] };
const header = {
  taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false,
  completedRows: [complete], incompleteRows: [first, held],
};
const names = new Map([["user-1", "Alice"]]);
const members = [{ ordinal: 3, taskId: "22222222-2222-4222-8222-222222222222", org: "bench", name: "task-3", version: 2 }];
const query = { limit: 1, incompleteOffset: 0, missingLimit: 1, missingOffset: 1, heldRound: fixture.rest.nearest_incomplete_round.round_key };

afterEach(() => vi.unstubAllGlobals());

describe("Zero dataset rounds", () => {
  it("matches the independently serialized REST page for a moved hold and second missing page", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(fixture.rest), { status: 200, headers: { "Content-Type": "application/json" } })));
    const rest = await fetchDatasetLeaderboard("11111111-1111-4111-8111-111111111111", undefined, query);
    expect(zeroDatasetRoundsToPage(header, { names, members, query })).toEqual(rest);
  });

  it("preserves Zero's tie order, total and full unbounded completed list", () => {
    const rows = Array.from({ length: 1002 }, (_, index) => ({
      ...complete, roundId: null,
      publicRow: { ...complete.publicRow, round_number: index + 1 },
    }));
    const page = zeroDatasetRoundsToPage({ ...header, completeRoundCount: 1002, completedRows: rows }, {
      names, members: [], query: { section: "completed" },
    });
    expect(page?.total).toBe(1002);
    expect(page?.items).toHaveLength(1002);
    expect(page?.items.map((row) => row.roundNumber)).toEqual(rows.map((_, index) => index + 1));
    expect(page?.nearestIncompleteRound).toBeNull();
    expect(page?.incompleteRoundTotal).toBe(0);
  });

  it("preserves live names and labels unattributed or blank credited shares as REST does", () => {
    const row = { ...complete, publicRow: { ...complete.publicRow, contributor_shares: [
      { user_id: "user-1", attributed: true, task_count: 2 },
      { user_id: "user-2", attributed: true, task_count: 1 },
      { user_id: null, attributed: false, task_count: 1 },
    ] } };
    const page = zeroDatasetRoundsToPage({ ...header, completedRows: [row] }, {
      names: new Map([["user-1", "  Ada  "], ["user-2", "  "]]), members: [], query: { section: "completed" },
    });
    expect(page?.items[0].contributors).toEqual([
      { name: "Ada", taskCount: 2 }, { name: "Contributor", taskCount: 1 }, { name: "Imported", taskCount: 1 },
    ]);
  });

  it("includes the live round registry and latest analysis IDs", () => {
    const row = { ...complete, roundId: "33333333-3333-4333-8333-333333333333", completedRound: {
      latestAnalysisId: "44444444-4444-4444-8444-444444444444",
    } };
    const page = zeroDatasetRoundsToPage({ ...header, completedRows: [row] }, {
      names, members: [], query: { section: "completed" },
    });
    expect(page?.items[0].roundId).toBe("33333333-3333-4333-8333-333333333333");
    expect(page?.items[0].latestAnalysisId).toBe("44444444-4444-4444-8444-444444444444");
  });

  it("reflects changes to flags alone", () => {
    const opts = { names, members: [], query: { section: "completed" as const } };
    const before = zeroDatasetRoundsToPage(header, opts);
    const after = zeroDatasetRoundsToPage({ ...header, scoresUpdating: true, scoresStale: true }, opts);
    expect(after).toEqual({ ...before, scoresUpdating: true, scoresStale: true });
  });

  it("returns no page for an incomplete, wrong or duplicate current member window", () => {
    for (const invalid of [[], [{ ...members[0], ordinal: 1 }], [members[0], members[0]]]) {
      expect(zeroDatasetRoundsToPage(header, { names, members: invalid, query })).toBeUndefined();
    }
  });

  it("uses the requested position when a held key disappears and preserves an empty window", () => {
    const page = zeroDatasetRoundsToPage({ ...header, incompleteRows: [first] }, {
      names, members: [], query: { ...query, missingOffset: 1 },
    });
    expect(page?.incompleteRoundOffset).toBe(0);
    expect(page?.nearestIncompleteRound?.roundKey).toEqual(first.publicRow.round_key);
    expect(page?.nearestIncompleteRound?.missingTasks).toEqual([]);
    expect(page?.nearestIncompleteRound?.missingTaskTotal).toBe(1);
  });

  it("pages completed rows only when a caller explicitly requests a window", () => {
    const later = { ...complete, publicRow: { ...complete.publicRow, round_number: 2 } };
    const page = zeroDatasetRoundsToPage({ ...header, completeRoundCount: 2, completedRows: [complete, later] }, {
      names, members: [], query: { section: "completed", limit: 1, offset: 1 },
    });
    expect(page?.total).toBe(2);
    expect(page?.offset).toBe(1);
    expect(page?.items.map((row) => row.roundNumber)).toEqual([2]);
  });
});

describe("team facet rounds", () => {
  const team = { workflow_enriched: true, competitor_kind: "team", team: { label: "Astra/builder", seats: [{ name: "dev", role: "builder", model: "Astra" }] } };
  const filters = { seat_filters: [{ role: ["builder"] }], min_score: 0.4 };
  const synced = {
    ...header, completeRoundCount: 3,
    completedRows: [
      { publicRow: { ...complete.publicRow, competitor_kind: "single", workflow_enriched: true } },
      { publicRow: { ...complete.publicRow, ...team, score: 0.6, round_number: 2 } },
      { publicRow: { ...complete.publicRow, ...team, score: 0.5, round_number: 3 } },
    ],
    incompleteRows: [
      { ...first, publicRow: { ...first.publicRow, ...team, score_so_far: 0.1 } },
      { ...held, publicRow: { ...held.publicRow, ...team } },
    ],
  };

  it.each(["completedRows", "incompleteRows"] as const)("shows Building for workflow reads with a pre-enrichment round in %s", (list) => {
    const legacy = structuredClone(synced);
    Reflect.deleteProperty(legacy[list][1].publicRow, "workflow_enriched");
    for (const filters of [{ competitor_kind: "team" as const }, { seat_filters: [{ role: ["builder"] }] },
      { step: "build", min_score: 0 }, { step: "build", max_score: 0, include_unscored: true }]) {
      const waiting = zeroDatasetRoundsToPage(legacy, { names, members, query: { ...query, filters } });
      expect(waiting).toMatchObject({ building: true, items: [], total: 0, nearestIncompleteRound: null });
      expect(waiting?.workflows).toBeUndefined();
    }
    for (const filters of [{ step: "build" }, { min_score: 0 }]) {
      expect(zeroDatasetRoundsToPage(legacy, { names, members, query: { ...query, filters } })).toBeDefined();
    }
    const page = zeroDatasetRoundsToPage(synced, { names, members, query: {
      ...query, filters: { step: "build", min_score: 0, include_unscored: true },
    } });
    expect(page?.total).toBe(3);
    expect(page?.items[0]).not.toHaveProperty("workflow_enriched");
    expect(page?.nearestIncompleteRound).not.toHaveProperty("workflow_enriched");
  });

  it("filters completed rounds before paging and preserves their original ranks", () => {
    const page = zeroDatasetRoundsToPage(synced, { names, members, query: { ...query, filters, offset: 1 } });
    expect(page).toMatchObject({ total: 2, offset: 1, limit: 1, items: [{ rank: 3, roundNumber: 3 }],
      workflows: { roles: ["builder"], counts: { team: 4, single: 1 } } });
  });

  it("filters score so far before selecting progress and its missing task window", () => {
    const page = zeroDatasetRoundsToPage(synced, { names, members, query: {
      section: "progress", filters, missingOffset: 1, missingLimit: 1,
    } });
    expect(page).toMatchObject({ incompleteRoundTotal: 1, incompleteRoundOffset: 0,
      nearestIncompleteRound: { roundKey: query.heldRound, missingTasks: [{ name: "bench/task-3" }] } });
  });

  it("shows Building for filtered rounds that predate competitor metadata", () => {
    expect(zeroDatasetRoundsToPage(header, { names, members, query: { ...query, filters } })?.building).toBe(true);
    expect(zeroDatasetRoundsToPage(header, { names, members, query: { filters: { step: "review", max_score: 0 } } })?.building).toBe(true);
  });

  it("defers invalid score bounds to REST on a complete replica", () => {
    for (const bounds of [{ min_score: 1, max_score: 0 }, { min_score: -Infinity }, { max_score: Number.NaN }]) {
      expect(zeroDatasetRoundsToPage(synced, { names, members, query: { ...query, filters: { ...bounds, include_unscored: true } } })).toBeUndefined();
    }
  });

  it("defers empty and excessive seat predicates to REST even on a complete replica", () => {
    const many = Array.from({ length: 17 }, (_, i) => ({ role: ["builder", String(i)] }));
    /** Read completed rounds without requiring an incomplete member window. */
    const read = (seat_filters: { role?: string[] }[]) =>
      zeroDatasetRoundsToPage(synced, { names, members: [], query: { section: "completed", filters: { seat_filters } } });
    expect(read(many.slice(0, 16))?.total).toBe(2);
    expect(read([{}])).toBeUndefined();
    expect(read(many)).toBeUndefined();
  });
});

describe("workflow modes of a Zero page", () => {
  // `test_workflow_modes_match_the_cases_the_page_reads` checks REST's descriptor against this file.
  const cases: { name: string; declared: ("single" | "team" | "multi_step")[]; rounds: object[]; modes: string[] }[] =
    JSON.parse(readFileSync("../services/api/tests/fixtures/workflow_modes.json", "utf8"));
  /** The modes the page shows for these rounds under a header with *taskModes*. */
  const modes = (rounds: object[], taskModes?: typeof cases[number]["declared"] | null) => selectZeroRounds({
    ...header, workflows: undefined as Workflows, taskModes, completeRoundCount: rounds.length, incompleteRows: [], completedRows: rounds.map((publicRow) => ({ publicRow })),
  })?.workflows?.modes;

  it.each(cases)("joins what the tasks declare: $name", ({ declared, rounds, modes: expected }) => {
    expect(modes(rounds, declared)).toEqual(expected);
  });

  it("shows only the modes of its rounds until the header's modes are filled", () => {
    const team = { competitor_kind: "team", team: { label: "A/dev", seats: [{ name: "dev" }] } };
    expect(modes([team], null)).toEqual(["team"]);
    expect(modes([], undefined)).toEqual([]);
  });
});
