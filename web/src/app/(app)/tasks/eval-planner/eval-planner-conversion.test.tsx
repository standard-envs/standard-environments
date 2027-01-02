import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { DatasetRequestError } from "@/data/dataset-client";
import {
  EvalPlannerConflictError,
  type EvalPlan,
  type EvalPlanDetail,
} from "@/data/eval-planner-client";
import * as client from "@/data/eval-planner-client";

import { EvalPlannerConversion } from "./eval-planner-conversion";
import { useDraftWrites, type DraftWrites } from "./eval-planner-writes";

/** Start with an emulator match and override fields for each component. */
function conversionItem(over: Record<string, unknown> = {}) {
  return {
    node_id: "github-api",
    label: "GitHub API",
    kind: "external_saas",
    provider: "github",
    fidelity: "extended",
    resolution: "reuse_emulator",
    match_source: "mcp_servers",
    match_name: "fullsend",
    match_path: "examples/mcp-servers/fullsend",
    method: "reuse",
    intercept_mode: "base_url_env",
    hardcoded_host: null,
    missing_methods: [],
    gaps: [],
    wiring_notes: ["Point GITHUB_API_URL at fullsend."],
    prompt_notes: [],
    conflict_notes: [],
    human_notes: [],
    manual_links: [],
    summary: "Reuse fullsend emulator",
    needs_agent_action: false,
    candidates: [],
    ...over,
  };
}

/** Wrap the conversion and optional graph in the plan fields the view reads. */
function samplePlan(conversion: unknown, graph?: unknown): EvalPlan {
  return {
    id: "billing-eval",
    name: "Billing Eval",
    conversion,
    ...(graph !== undefined ? { graph } : {}),
  };
}

/** Build a sample graph matching the conversion items. */
function sampleGraph() {
  return {
    nodes: [
      { id: "github-api", kind: "external_saas", label: "GitHub API", fidelity: "extended" },
      {
        id: "mimo-slack",
        kind: "external_saas",
        label: "Slack Notifications",
        fidelity: "extended",
        override: { resolution: "reuse_emulator", match_name: "mimo:slack" },
      },
      { id: "seed-collector", kind: "state_collector", label: "Order Seed Collector", fidelity: "simplified" },
      { id: "ci-runner", kind: "workflow_ci", label: "CI Runner", fidelity: "extended" },
      { id: "app-db", kind: "database", label: "App Postgres", fidelity: "simplified" },
      { id: "crm-sync", kind: "external_saas", label: "CRM Sync", fidelity: "extended" },
    ],
    edges: [{ id: "e1", source: "ci-runner", target: "github-api", kind: "depends_on" }],
  };
}

/** Combine gaps, harvesters, reused components, containers, directives, and excluded items. */
function sampleConversion(over: Record<string, unknown> = {}) {
  return {
    generated_at: "2027-01-01T08:00:00Z",
    input_digest: "abc123",
    counts: {
      reuse_emulator: 2,
      reuse_gym_component: 1,
      keep_real_container: 1,
      extend_existing_fake: 1,
      build_new_fake: 1,
      runtime_boundary: 0,
    },
    fidelity_counts: { extended: 4, simplified: 2 },
    catalog_counts: { total_indexed: 4890 },
    available_gyms: ["rex-agent-teams", "billing-gym"],
    available_emulators: ["fullsend", "mimo:slack"],
    collector_count: 1,
    gap_count: 2,
    in_scope_count: 6,
    excluded_count: 1,
    excluded_items: [
      {
        node_id: "analytics-sdk",
        label: "Analytics SDK",
        kind: "external_saas",
        scope_track: "telemetry",
        scope_reason: "Marked out of scope",
      },
    ],
    human_notes: [
      {
        note_id: "note-1",
        note_kind: "replace_behavior",
        label: "Offline CRM rule",
        text: "Stub CRM writes locally.",
        target_labels: ["CRM Sync"],
      },
    ],
    manual_connections: [
      {
        edge_id: "edge-m1",
        source_label: "CI Runner",
        label: "triggers",
        target_label: "CRM Sync",
      },
    ],
    items: [
      conversionItem(),
      conversionItem({
        node_id: "mimo-slack",
        label: "Slack Notifications",
        provider: "slack",
        resolution: "reuse_emulator",
        match_name: "mimo:slack",
        match_path: "examples/mcp-servers/slack_post",
        summary: "Reuse MiMo SQLite simulation suite",
        conflict_notes: ["Multiple Slack candidates exist; verify method coverage."],
        needs_agent_action: true,
        candidates: [
          {
            id: "mimo:slack",
            name: "mimo:slack",
            suite: "MiMo",
            tier: "sim_tool",
            path: "examples/mcp-servers/slack_post",
            quality_rating: "strong",
            fit_note: "Full channel and thread history.",
          },
          {
            id: "slack",
            name: "slack",
            suite: "App Library",
            tier: "app_library",
            path: "examples/mcp-servers/slack",
            quality_rating: "partial",
            fit_note: "Missing reactions API.",
          },
          {
            id: "slack-ext",
            name: "slack-ext",
            tier: "provenance_only",
            quality_rating: "unusable",
            fit_note: "External live reference only.",
          },
          {
            id: "slack-alt-1",
            name: "slack-alt-1",
            tier: "sim_tool",
            quality_rating: "domain_only",
            description: "Narrow webhook sender.",
          },
          {
            id: "slack-alt-2",
            name: "slack-alt-2",
            tier: "sim_tool",
            quality_rating: "schema_only",
            description: "OpenAPI schema only.",
          },
        ],
      }),
      conversionItem({
        node_id: "seed-collector",
        label: "Order Seed Collector",
        kind: "state_collector",
        provider: "stripe",
        fidelity: "simplified",
        resolution: "extend_existing_fake",
        match_source: "state_packs",
        match_name: "synthetic-seed-fixture",
        match_path: null,
        method: "state_harvester",
        intercept_mode: "none",
        needs_agent_action: false,
      }),
      conversionItem({
        node_id: "ci-runner",
        label: "CI Runner",
        kind: "workflow_ci",
        provider: "github_actions",
        resolution: "reuse_gym_component",
        match_source: "gym_template",
        match_name: "rex-agent-teams:ci",
        match_path: "gym-templates/rex-agent-teams",
        needs_agent_action: false,
      }),
      conversionItem({
        node_id: "app-db",
        label: "App Postgres",
        kind: "database",
        provider: "postgres",
        fidelity: "simplified",
        resolution: "keep_real_container",
        match_source: "ephemeral_local",
        match_name: "postgres:16",
        match_path: "docker-compose.yml",
        method: "real_container",
        intercept_mode: "docker_network",
        needs_agent_action: false,
      }),
      conversionItem({
        node_id: "crm-sync",
        label: "CRM Sync",
        provider: "hubspot",
        resolution: "build_new_fake",
        match_source: null,
        match_name: "hubspot-ext",
        match_path: "examples/mcp-servers/hubspot",
        method: "tls_intercept_shim",
        intercept_mode: "dns_tls_cert",
        hardcoded_host: "api.hubapi.com",
        missing_methods: ["contacts.batchUpsert"],
        gaps: ["Only external live connector exists; build an offline fake server."],
        wiring_notes: ["Expose /__admin/state and /__admin/reset."],
        prompt_notes: ["Human canvas spec (Replace Behavior): Stub CRM writes locally."],
        human_notes: [
          {
            note_id: "note-1",
            note_kind: "replace_behavior",
            label: "Offline CRM rule",
            text: "Stub CRM writes locally.",
            edge_label: "replaces_behavior",
          },
        ],
        needs_agent_action: true,
        suggestions: ["Should never be rendered from ungrounded suggestions key"],
      }),
    ],
    ...over,
  };
}

/** Build a plan detail receipt for direct-write tests. */
function receipt(plan: EvalPlan, version: number): EvalPlanDetail {
  return { format: 1, plan, version };
}

/** Mount `EvalPlannerConversion` with a real `useDraftWrites` hook and QueryClient. */
function WritesHarness({
  plan,
  planVersion,
  onReload,
}: {
  plan: EvalPlan;
  planVersion: number;
  onReload?: () => void;
}) {
  const writes: DraftWrites = useDraftWrites("owner-1");
  return (
    <EvalPlannerConversion
      plan={plan}
      planVersion={planVersion}
      writes={writes}
      onReload={onReload}
    />
  );
}

/** Wrap tests that exercise `useDraftWrites` in a fresh QueryClientProvider. */
function withQuery(ui: ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("renders 4 separate tables in local order, stat tiles, directives card, all candidates, and never calls fetch when read-only", () => {
  const fetchSpy = vi.fn(() => {
    throw new Error("EvalPlannerConversion must not call fetch");
  });
  vi.stubGlobal("fetch", fetchSpy);

  render(<EvalPlannerConversion plan={samplePlan(sampleConversion())} />);

  expect(screen.getByText("Step 2 · Convert & Build Plan")).toBeVisible();
  expect(screen.getByText(/Built from/).parentElement ?? screen.getByText(/Built from/)).toHaveTextContent(
    /4 Extended \+ 2 Simplified selections · matched against 4,890 indexed local apps & tools & 2 Gym Templates/,
  );

  const summary = screen.getByRole("region", { name: "Conversion summary" });
  expect(within(summary).getByText("Reused Emulators / Gym Parts").parentElement).toHaveTextContent("3");
  expect(within(summary).getByText("Ready State Harvesters").parentElement).toHaveTextContent("1");
  expect(within(summary).getByText("Real / Ephemeral Containers").parentElement).toHaveTextContent("1");
  expect(within(summary).getByText("Fakes / Harvesters to Build").parentElement).toHaveTextContent("2");

  const directives = screen.getByRole("region", { name: "Human Canvas Directives & Custom Links" });
  expect(within(directives).getAllByText("CRM Sync")).toHaveLength(2);
  expect(within(directives).getByText("Stub CRM writes locally.")).toBeVisible();
  expect(within(directives).getByText("CI Runner")).toBeVisible();
  expect(within(directives).getByText(/triggers/)).toBeVisible();

  const headings = screen.getAllByRole("heading", { level: 3 }).map((el) => (el.textContent ?? "").trim());
  const gapIdx = headings.findIndex((t) => t.startsWith("Fakes, Stubs & Harvesters to Build / Extend (2)"));
  const harvIdx = headings.findIndex((t) => t.startsWith("Ready State Collection Harvesters (1)"));
  const reusedIdx = headings.findIndex((t) => t.startsWith("Reused Local Emulators & Gym Components (3)"));
  const contIdx = headings.findIndex((t) => t.startsWith("Real / Ephemeral Containers & Runtime Boundaries (1)"));
  expect(gapIdx).toBeGreaterThan(-1);
  expect(gapIdx).toBeLessThan(harvIdx);
  expect(harvIdx).toBeLessThan(reusedIdx);
  expect(reusedIdx).toBeLessThan(contIdx);

  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  expect(within(gapsTable).getByText("CRM Sync")).toBeVisible();
  expect(within(gapsTable).getByText("api.hubapi.com")).toBeVisible();
  expect(within(gapsTable).getByText("contacts.batchUpsert")).toBeVisible();
  expect(within(gapsTable).getByText("Strong fit")).toBeVisible();
  expect(within(gapsTable).getByText("Partial")).toBeVisible();
  expect(within(gapsTable).getByText("Stub")).toBeVisible();
  expect(within(gapsTable).getByText("Narrow domain")).toBeVisible();
  expect(within(gapsTable).getByText("Schema only")).toBeVisible();
  expect(within(gapsTable).getByText("slack-alt-2")).toBeVisible();
  expect(within(gapsTable).getByText("Multiple Slack candidates exist; verify method coverage.")).toBeVisible();
  expect(within(gapsTable).getByText("Stub CRM writes locally.")).toBeVisible();

  const harvTable = screen.getByRole("table", { name: "Ready State Collection Harvesters" });
  expect(within(harvTable).getByText("Order Seed Collector")).toBeVisible();
  expect(within(harvTable).getByText("synthetic-seed-fixture")).toBeVisible();

  const reusedTable = screen.getByRole("table", { name: "Reused Local Emulators & Gym Components" });
  expect(within(reusedTable).getByText("GitHub API")).toBeVisible();
  expect(within(reusedTable).getByText("Slack Notifications")).toBeVisible();
  expect(within(reusedTable).getByText("CI Runner")).toBeVisible();
  expect(within(reusedTable).getByText("examples/mcp-servers/fullsend")).toBeVisible();

  const contTable = screen.getByRole("table", { name: "Real / Ephemeral Containers & Runtime Boundaries" });
  expect(within(contTable).getByText("App Postgres")).toBeVisible();
  expect(within(contTable).getByText("postgres:16")).toBeVisible();

  const excluded = screen.getByRole("region", { name: "Excluded components" });
  expect(within(excluded).getByText("Analytics SDK")).toBeVisible();
  expect(within(excluded).getByText("Marked out of scope")).toBeVisible();
  expect(screen.queryByText("Should never be rendered from ungrounded suggestions key")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Use this" })).not.toBeInTheDocument();
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("wires Use this, fidelity/Off switches, canvas click-through, brief, scope, and seeds callbacks", async () => {
  const user = userEvent.setup();
  const onFocusNode = vi.fn();
  const onOpenBrief = vi.fn();
  const onOpenScope = vi.fn();
  const onOpenSeeds = vi.fn();
  const onApplyScope = vi.fn();
  const onOverrideMatch = vi.fn();
  const onRecompute = vi.fn();

  render(
    <EvalPlannerConversion
      plan={samplePlan(sampleConversion())}
      onRecompute={onRecompute}
      onFocusNode={onFocusNode}
      onOpenBrief={onOpenBrief}
      onOpenScope={onOpenScope}
      onOpenSeeds={onOpenSeeds}
      onApplyScope={onApplyScope}
      onOverrideMatch={onOverrideMatch}
    />,
  );

  await user.click(screen.getByRole("button", { name: "Recompute conversion" }));
  expect(onRecompute).toHaveBeenCalledTimes(1);

  await user.click(screen.getByRole("button", { name: "Agent Brief: Scaffold & Wire Gaps" }));
  await user.click(screen.getByRole("button", { name: "Copy Build / HAR / Search Brief" }));
  expect(onOpenBrief).toHaveBeenNthCalledWith(1, "scaffold_gaps");
  expect(onOpenBrief).toHaveBeenNthCalledWith(2, "scaffold_gaps");

  await user.click(screen.getByRole("button", { name: "Edit Scope & Fidelity" }));
  expect(onOpenScope).toHaveBeenCalledTimes(1);

  await user.click(screen.getByRole("button", { name: /Open State Collection & Seeds/ }));
  expect(onOpenSeeds).toHaveBeenCalledTimes(1);

  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  await user.click(within(gapsTable).getByRole("button", { name: "CRM Sync" }));
  expect(onFocusNode).toHaveBeenCalledWith("crm-sync");

  const crmRow = within(gapsTable).getByRole("button", { name: "CRM Sync" }).closest("tr")!;
  await user.click(within(crmRow).getByRole("button", { name: "Switch to simplified" }));
  expect(onApplyScope).toHaveBeenNthCalledWith(1, { fidelity_overrides: { "crm-sync": "simplified" } });
  await user.click(within(crmRow).getByRole("button", { name: "Off" }));
  expect(onApplyScope).toHaveBeenNthCalledWith(2, { fidelity_overrides: { "crm-sync": "off" } });

  const harvTable = screen.getByRole("table", { name: "Ready State Collection Harvesters" });
  await user.click(within(harvTable).getByRole("button", { name: "Switch to extended" }));
  expect(onApplyScope).toHaveBeenNthCalledWith(3, { fidelity_overrides: { "seed-collector": "extended" } });

  const slackRow = within(gapsTable).getByRole("button", { name: "Slack Notifications" }).closest("tr")!;
  expect(within(slackRow).getByRole("button", { name: /Selected/ })).toBeDisabled();
  const useButtons = within(slackRow).getAllByRole("button", { name: "Use this" });
  // Four selectable alternatives exist (`slack`, `slack-alt-1`, `slack-alt-2`); `provenance_only` is hidden.
  expect(useButtons).toHaveLength(3);
  await user.click(useButtons[0]);
  expect(onOverrideMatch).toHaveBeenCalledWith(
    "mimo-slack",
    expect.objectContaining({ id: "slack", tier: "app_library", path: "examples/mcp-servers/slack" }),
  );
});

it("persists Use this override via updateEvalPlan (without match_path) then convertEvalPlan and retries convert alone on failure", async () => {
  const user = userEvent.setup();
  const plan = samplePlan(sampleConversion(), sampleGraph());
  const updateSpy = vi
    .spyOn(client, "updateEvalPlan")
    .mockResolvedValue(receipt(plan, 4));
  const convertSpy = vi
    .spyOn(client, "convertEvalPlan")
    .mockRejectedValueOnce(new DatasetRequestError("Temporary outage", 503))
    .mockResolvedValueOnce(receipt(plan, 5));

  withQuery(<WritesHarness plan={plan} planVersion={3} />);

  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  const slackRow = within(gapsTable).getByText("Slack Notifications").closest("tr")!;
  await user.click(within(slackRow).getAllByRole("button", { name: "Use this" })[0]);

  expect(updateSpy).toHaveBeenCalledTimes(1);
  const updateBody = updateSpy.mock.calls[0][1];
  expect(updateBody.expected_version).toBe(3);
  const targetNode = updateBody.graph!.nodes.find((n) => n.id === "mimo-slack") as Record<string, unknown>;
  expect(targetNode).toEqual({
    id: "mimo-slack",
    override: { resolution: "reuse_emulator", match_name: "slack" },
    user_locked: true,
  });
  expect(targetNode.override).not.toHaveProperty("match_path");
  expect(updateBody.graph!.edges).toEqual([{ id: "e1", source: "ci-runner", target: "github-api" }]);

  expect(convertSpy).toHaveBeenCalledTimes(1);
  expect(convertSpy.mock.calls[0][1].expected_version).toBe(4);
  expect(await screen.findByText(/Override saved, but gaps are out of date/)).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(updateSpy).toHaveBeenCalledTimes(1);
  expect(convertSpy).toHaveBeenCalledTimes(2);
  expect(convertSpy.mock.calls[1][1]).toEqual(convertSpy.mock.calls[0][1]);
  expect(screen.queryByText(/Override saved, but gaps are out of date/)).not.toBeInTheDocument();
});

it("persists fidelity switches via scopeEvalPlan and offers Reload draft on newer_version conflict", async () => {
  const user = userEvent.setup();
  const plan = samplePlan(sampleConversion(), sampleGraph());
  const onReload = vi.fn();
  const scopeSpy = vi
    .spyOn(client, "scopeEvalPlan")
    .mockRejectedValueOnce(
      new EvalPlannerConflictError({ error: "newer_version", summary: "Stale draft", version: 9 }),
    )
    .mockResolvedValueOnce(receipt(plan, 4));

  withQuery(<WritesHarness plan={plan} planVersion={3} onReload={onReload} />);

  const contTable = screen.getByRole("table", { name: "Real / Ephemeral Containers & Runtime Boundaries" });
  await user.click(within(contTable).getByRole("button", { name: "Off" }));

  expect(scopeSpy).toHaveBeenCalledTimes(1);
  expect(scopeSpy.mock.calls[0][1]).toMatchObject({
    expected_version: 3,
    fidelity_overrides: { "app-db": "off" },
    auto_convert: true,
  });
  expect(await screen.findByText(/newer version/i)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Reload draft" }));
  expect(onReload).toHaveBeenCalledTimes(1);
});

it("handles missing, malformed, and prototype-named conversion fields safely", () => {
  const plan = samplePlan({
    catalog_counts: { total_indexed: 0 },
    items: [
      null,
      "bad-row",
      {},
      {
        node_id: "proto-item",
        resolution: "constructor",
        fidelity: "toString",
        gaps: ["Needs review"],
        missing_methods: [],
        wiring_notes: [123, "Valid wiring note"],
        human_notes: [null, { label: "", text: "Fallback note text", note_kind: "valueOf" }],
        candidates: [{ id: "alt-1", tier: "custom_tier", quality_rating: "toString" }, null],
        needs_agent_action: true,
      },
      {
        node_id: "quiet-item",
        label: "Quiet Service",
        resolution: "reuse_emulator",
        needs_agent_action: false,
      },
    ],
    excluded_items: [null, {}, { node_id: "ex-1" }],
  });

  render(<EvalPlannerConversion plan={plan} />);

  expect(screen.getByText("5 conversion entries could not be displayed.")).toBeVisible();
  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  expect(within(gapsTable).getByText("proto-item")).toBeVisible();
  expect(within(gapsTable).getByText("constructor")).toBeVisible();
  expect(within(gapsTable).getByText("toString")).toBeVisible();
  expect(within(gapsTable).getByText("Valid wiring note")).toBeVisible();
  expect(within(gapsTable).getByText("Fallback note text")).toBeVisible();

  const reusedTable = screen.getByRole("table", { name: "Reused Local Emulators & Gym Components" });
  expect(within(reusedTable).getByText("Quiet Service")).toBeVisible();

  const excluded = screen.getByRole("region", { name: "Excluded components" });
  expect(within(excluded).getByText("ex-1")).toBeVisible();
});

it("renders empty states for missing conversion and empty tables, respecting busy and held states", async () => {
  const user = userEvent.setup();
  const onRecompute = vi.fn();

  const { rerender } = render(
    <EvalPlannerConversion plan={samplePlan(null)} onRecompute={onRecompute} />,
  );
  expect(screen.getByText("No conversion generated yet")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Convert to Eval Apps Plan" }));
  expect(onRecompute).toHaveBeenCalledTimes(1);

  rerender(
    <EvalPlannerConversion
      plan={samplePlan({ items: [], excluded_items: [] })}
      onRecompute={onRecompute}
      busy
    />,
  );
  expect(screen.getByRole("button", { name: "Recompute conversion" })).toBeDisabled();
  expect(screen.queryByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" })).not.toBeInTheDocument();
  expect(screen.queryByRole("table", { name: "Ready State Collection Harvesters" })).not.toBeInTheDocument();
  expect(screen.getByRole("table", { name: "Reused Local Emulators & Gym Components" })).toBeVisible();
  expect(screen.getByRole("table", { name: "Real / Ephemeral Containers & Runtime Boundaries" })).toBeVisible();

  rerender(
    <EvalPlannerConversion
      plan={samplePlan(sampleConversion())}
      onRecompute={onRecompute}
      held
    />,
  );
  expect(screen.getByRole("button", { name: "Recompute conversion" })).toBeDisabled();
});

it.each([
  ["items", null, { excluded_items: [{ node_id: "archive" }] }, "archive"],
  ["excluded_items", {}, { items: [conversionItem()] }, "GitHub API"],
] as const)("reports malformed %s while keeping the other list visible", (field, value, other, label) => {
  const plan = samplePlan({ ...other, [field]: value });
  const { rerender } = render(<EvalPlannerConversion plan={plan} />);
  expect(screen.getByText("1 conversion entry could not be displayed.")).toBeVisible();
  expect(screen.getByText(label)).toBeVisible();

  rerender(<EvalPlannerConversion plan={samplePlan(other)} />);
  expect(screen.queryByText(/could not be displayed/)).not.toBeInTheDocument();
  expect(screen.getByText(label)).toBeVisible();
});

it("keeps unreadable gap data out of the conversion tables unless the action flag settles the row", () => {
  const plan = samplePlan({
    items: [
      { node_id: "billing", gaps: "Review API" },
      { node_id: "orders", missing_methods: null },
      { node_id: "catalog", gaps: [null, " "] },
      { node_id: "storage", gaps: {}, missing_methods: ["put"] },
      { node_id: "queue", gaps: ["Retry failed deliveries"], missing_methods: {} },
      { node_id: "search", needs_agent_action: true, gaps: null },
      { node_id: "cache", needs_agent_action: false, resolution: "reuse_emulator", gaps: ["Optional"], missing_methods: null },
    ],
  });
  render(<EvalPlannerConversion plan={plan} />);

  expect(screen.getByText("3 conversion entries could not be displayed.")).toBeVisible();
  expect(screen.queryByText(/^(billing|orders|catalog)$/)).not.toBeInTheDocument();
  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  expect(within(gapsTable).getByText("put")).toBeVisible();
  expect(within(gapsTable).getByText("Retry failed deliveries")).toBeVisible();
  expect(within(gapsTable).getByText("search")).toBeVisible();
  const reusedTable = screen.getByRole("table", { name: "Reused Local Emulators & Gym Components" });
  expect(within(reusedTable).getByText("cache")).toBeVisible();
});

it("hides Retry on 422 refusals, keeps convert-failed alerts visible after refresh bumps version, and matches candidates by id only", async () => {
  const user = userEvent.setup();
  const plan = samplePlan(
    sampleConversion({
      items: [
        conversionItem({
          node_id: "mimo-slack",
          label: "Slack Notifications",
          match_name: "slack-1",
          needs_agent_action: true,
          candidates: [
            { id: "slack-1", name: "Slack", tier: "sim_tool" },
            { id: "slack-2", name: "slack-1", tier: "app_library" },
            { id: "", name: "slack-1", tier: "sim_tool" },
          ],
        }),
      ],
    }),
    sampleGraph(),
  );
  const scopeSpy = vi
    .spyOn(client, "scopeEvalPlan")
    .mockRejectedValueOnce(new DatasetRequestError("Invalid override", 422));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { rerender } = render(
    <QueryClientProvider client={queryClient}>
      <WritesHarness plan={plan} planVersion={3} />
    </QueryClientProvider>,
  );

  // Only candidate with matching `id === "slack-1"` is selected; name collisions stay selectable or hidden.
  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  expect(within(gapsTable).getAllByRole("button", { name: /Selected/ })).toHaveLength(1);
  expect(within(gapsTable).getAllByRole("button", { name: "Use this" })).toHaveLength(1);

  // HTTP 422 refusal offers Dismiss but never Retry.
  await user.click(within(gapsTable).getByRole("button", { name: "Off" }));
  expect(scopeSpy).toHaveBeenCalledTimes(1);
  expect(await screen.findByText("Invalid override")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Dismiss" }));
  expect(screen.queryByText("Invalid override")).not.toBeInTheDocument();

  // Partial failure stays visible when refresh bumps planVersion above expectedVersion, hiding stale Retry.
  vi.spyOn(client, "updateEvalPlan").mockResolvedValueOnce(receipt(plan, 4));
  vi.spyOn(client, "convertEvalPlan").mockRejectedValueOnce(new DatasetRequestError("Down", 503));
  await user.click(within(gapsTable).getByRole("button", { name: "Use this" }));
  expect(await screen.findByText(/Override saved, but gaps are out of date/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();

  rerender(
    <QueryClientProvider client={queryClient}>
      <WritesHarness plan={plan} planVersion={5} />
    </QueryClientProvider>,
  );
  expect(screen.getByText(/Override saved, but gaps are out of date/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();

  // The error banner stays visible even when a refresh clears conversion.
  rerender(
    <QueryClientProvider client={queryClient}>
      <WritesHarness plan={samplePlan(null, sampleGraph())} planVersion={4} />
    </QueryClientProvider>,
  );
  expect(screen.getByText("No conversion generated yet")).toBeVisible();
  expect(screen.getByText(/Override saved, but gaps are out of date/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
});

it("renders full container notes, user-facing resolution labels, and human note label fallback", () => {
  const plan = samplePlan(
    sampleConversion({
      human_notes: [
        {
          note_id: "note-label-only",
          note_kind: "wiring",
          label: "Wire local webhook",
          text: "",
          target_labels: ["CRM Sync"],
        },
        {
          note_id: "note-target-only",
          note_kind: "wiring",
          label: "",
          text: "",
          target_labels: ["App Postgres"],
        },
      ],
      items: [
        conversionItem({
          node_id: "app-db",
          label: "App Postgres",
          kind: "database",
          resolution: "keep_real_container",
          match_name: "postgres:16",
          wiring_notes: ["Run postgres:16 on port 5432.", "Mount init.sql read-only."],
          conflict_notes: ["Local version differs from prod 15."],
          needs_agent_action: false,
        }),
        conversionItem({
          node_id: "edge-proxy",
          label: "Edge Proxy",
          kind: "runtime_boundary",
          resolution: "runtime_boundary",
          match_name: "envoy",
          wiring_notes: [],
          conflict_notes: [],
          summary: "Boundary summary fallback.",
          needs_agent_action: false,
        }),
        conversionItem({
          node_id: "github-api",
          label: "GitHub API",
          resolution: "reuse_emulator",
          needs_agent_action: false,
        }),
        conversionItem({
          node_id: "ci-runner",
          label: "CI Runner",
          resolution: "reuse_gym_component",
          needs_agent_action: false,
        }),
        conversionItem({
          node_id: "crm-sync",
          label: "CRM Sync",
          resolution: "build_new_fake",
          needs_agent_action: true,
        }),
        conversionItem({
          node_id: "stripe-fake",
          label: "Stripe Fake",
          resolution: "extend_existing_fake",
          needs_agent_action: true,
        }),
      ],
    }),
  );

  render(<EvalPlannerConversion plan={plan} />);

  const contTable = screen.getByRole("table", { name: "Real / Ephemeral Containers & Runtime Boundaries" });
  expect(within(contTable).getByText("Run postgres:16 on port 5432.")).toBeVisible();
  expect(within(contTable).getByText("Mount init.sql read-only.")).toBeVisible();
  expect(within(contTable).getByText("Local version differs from prod 15.")).toBeVisible();
  expect(within(contTable).getByText("Boundary summary fallback.")).toBeVisible();
  expect(within(contTable).getByText("Real container")).toBeVisible();
  expect(within(contTable).getByText("Runtime boundary")).toBeVisible();
  expect(within(contTable).queryByText("keep_real_container")).not.toBeInTheDocument();
  expect(within(contTable).queryByText("runtime_boundary")).not.toBeInTheDocument();

  const reusedTable = screen.getByRole("table", { name: "Reused Local Emulators & Gym Components" });
  expect(within(reusedTable).getByText("Emulator")).toBeVisible();
  expect(within(reusedTable).getByText("Gym component")).toBeVisible();
  expect(within(reusedTable).queryByText("reuse_emulator")).not.toBeInTheDocument();
  expect(within(reusedTable).queryByText("reuse_gym_component")).not.toBeInTheDocument();

  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  expect(within(gapsTable).getByText("Build new fake")).toBeVisible();
  expect(within(gapsTable).getByText("Extend fake")).toBeVisible();
  expect(within(gapsTable).queryByText("build_new_fake")).not.toBeInTheDocument();
  expect(within(gapsTable).queryByText("extend_existing_fake")).not.toBeInTheDocument();

  const directives = screen.getByRole("region", { name: "Human Canvas Directives & Custom Links" });
  expect(within(directives).getByText("Wire local webhook")).toBeVisible();
  expect(within(directives).getAllByText("(empty sticky note)")).toHaveLength(1);
});

it("keeps Retry across version refresh after lost update reply, renders full human note fields, sole candidates, and fallback resolutions", async () => {
  const user = userEvent.setup();
  const plan = samplePlan(
    sampleConversion({
      human_notes: [
        {
          note_id: "note-full",
          note_kind: "replace_behavior",
          label: "Offline CRM rule",
          edge_label: "replaces_behavior",
          text: "Stub CRM writes locally.",
          target_labels: ["CRM Sync"],
        },
      ],
      items: [
        conversionItem({
          node_id: "mimo-slack",
          label: "Slack Notifications",
          match_name: "mimo:slack",
          needs_agent_action: true,
          human_notes: [
            {
              note_id: "note-inline",
              note_kind: "wiring",
              label: "Slack hook",
              edge_label: "wires_into",
              text: "Route webhooks locally.",
            },
          ],
          candidates: [
            {
              id: "slack",
              name: "slack",
              tier: "app_library",
              quality_rating: "partial",
              fit_note: "Sole alternative fit note.",
            },
          ],
        }),
        conversionItem({
          node_id: "custom-fake",
          label: "Custom Fake",
          kind: "external_saas",
          resolution: "extend_existing_fake",
          match_name: "custom-base",
          needs_agent_action: false,
          summary: "Extended without action needed.",
          wiring_notes: [],
          conflict_notes: [],
        }),
      ],
    }),
    sampleGraph(),
  );
  const updateSpy = vi
    .spyOn(client, "updateEvalPlan")
    .mockRejectedValueOnce(new DatasetRequestError("Response dropped", 503))
    .mockResolvedValueOnce(receipt(plan, 4));
  const convertSpy = vi
    .spyOn(client, "convertEvalPlan")
    .mockResolvedValueOnce(receipt(plan, 5));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { rerender } = render(
    <QueryClientProvider client={queryClient}>
      <WritesHarness plan={plan} planVersion={3} />
    </QueryClientProvider>,
  );

  // Shared HumanNoteContent renders label, edge_label, and text together in both places.
  const directives = screen.getByRole("region", { name: "Human Canvas Directives & Custom Links" });
  expect(within(directives).getByText("Offline CRM rule")).toBeVisible();
  expect(within(directives).getByText("replaces_behavior")).toBeVisible();
  expect(within(directives).getByText("Stub CRM writes locally.")).toBeVisible();

  const gapsTable = screen.getByRole("table", { name: "Fakes, Stubs & Harvesters to Build / Extend" });
  expect(within(gapsTable).getByText("Slack hook")).toBeVisible();
  expect(within(gapsTable).getByText("wires_into")).toBeVisible();
  expect(within(gapsTable).getByText("Route webhooks locally.")).toBeVisible();

  // Sole candidate renders its fit details and selectable Use this button.
  expect(within(gapsTable).getByText("Sole alternative fit note.")).toBeVisible();

  // Fallback table and summary tile keep non-collector, non-action items with other resolutions visible.
  const otherTable = screen.getByRole("table", { name: "Other Resolved Components" });
  expect(within(otherTable).getByText("Custom Fake")).toBeVisible();
  expect(within(otherTable).getByText("Extend fake")).toBeVisible();
  expect(within(otherTable).getByText("Extended without action needed.")).toBeVisible();
  const summary = screen.getByRole("region", { name: "Conversion summary" });
  expect(within(summary).getByText("Other Resolved Components").parentElement).toHaveTextContent("1");

  // Lost /update response followed by refresh to v4 keeps Retry visible and replays exact request_id.
  await user.click(within(gapsTable).getByRole("button", { name: "Use this" }));
  expect(updateSpy).toHaveBeenCalledTimes(1);
  const firstUpdateBody = updateSpy.mock.calls[0][1];
  expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();

  rerender(
    <QueryClientProvider client={queryClient}>
      <WritesHarness plan={plan} planVersion={4} />
    </QueryClientProvider>,
  );
  const retryButton = screen.getByRole("button", { name: "Retry" });
  expect(retryButton).toBeVisible();
  await user.click(retryButton);
  expect(updateSpy).toHaveBeenCalledTimes(2);
  expect(updateSpy.mock.calls[1][1]).toEqual(firstUpdateBody);
  expect(convertSpy).toHaveBeenCalledTimes(1);
  expect(convertSpy.mock.calls[0][1].expected_version).toBe(4);
});
