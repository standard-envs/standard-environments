import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { EvalPlan } from "@/data/eval-planner-client";

import { EvalPlannerConversion } from "./eval-planner-conversion";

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

/** Wrap the conversion in the plan fields the view reads. */
function samplePlan(conversion: unknown): EvalPlan {
  return {
    id: "billing-eval",
    name: "Billing Eval",
    conversion,
  };
}

/** Combine matched components, gaps and an excluded component in one conversion. */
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
            tier: "sim_tool",
            path: "examples/mcp-servers/slack_post",
          },
          {
            id: "slack",
            name: "slack",
            tier: "app_library",
            path: "examples/mcp-servers/slack",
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

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("renders summary tiles, resolution tiers, excluded items, and all grounded item fields", () => {
  const fetchSpy = vi.fn(() => {
    throw new Error("EvalPlannerConversion must not call fetch");
  });
  vi.stubGlobal("fetch", fetchSpy);

  render(<EvalPlannerConversion plan={samplePlan(sampleConversion())} />);

  expect(screen.getByText("Billing Eval")).toBeVisible();
  expect(screen.getByText("billing-eval")).toBeVisible();
  expect(screen.getByText("2027-01-01T08:00:00Z")).toBeVisible();

  const summary = screen.getByRole("region", { name: "Conversion summary" });
  expect(within(summary).getByText("In scope").parentElement).toHaveTextContent("In scope64 extended · 2 simplified · 1 collector");
  expect(within(summary).getByText("Unresolved gaps").parentElement).toHaveTextContent("Unresolved gaps2");
  expect(within(summary).getByText("Matched").parentElement).toHaveTextContent("Matched4");
  expect(within(summary).getByText("Excluded").parentElement).toHaveTextContent("Excluded1");
  expect(within(summary).getByText("Excluded").parentElement).not.toHaveTextContent("collector");
  expect(within(summary).getByText("Emulator 2")).toBeVisible();
  expect(within(summary).getByText("Gym component 1")).toBeVisible();
  expect(within(summary).getByText("Real container 1")).toBeVisible();
  expect(within(summary).getByText("Extend fake 1")).toBeVisible();
  expect(within(summary).getByText("Build new fake 1")).toBeVisible();
  expect(within(summary).queryByText(/Runtime boundary/)).not.toBeInTheDocument();

  const itemsList = screen.getByRole("list", { name: "Conversion components" });
  expect(within(itemsList).getAllByRole("listitem")).toHaveLength(6);
  expect(within(itemsList).getByText("CRM Sync")).toBeVisible();
  expect(within(itemsList).getByText("crm-sync")).toBeVisible();
  expect(within(itemsList).getByText("api.hubapi.com")).toBeVisible();
  expect(within(itemsList).getByText("contacts.batchUpsert")).toBeVisible();
  expect(
    within(itemsList).getByText("Only external live connector exists; build an offline fake server."),
  ).toBeVisible();
  expect(
    within(itemsList).getByText("Multiple Slack candidates exist; verify method coverage."),
  ).toBeVisible();
  expect(within(itemsList).getByText("Expose /__admin/state and /__admin/reset.")).toBeVisible();
  expect(
    within(itemsList).getByText("Human canvas spec (Replace Behavior): Stub CRM writes locally."),
  ).toBeVisible();
  expect(within(itemsList).getByText("Offline CRM rule")).toBeVisible();
  expect(within(itemsList).getByText("Stub CRM writes locally.")).toBeVisible();
  expect(within(itemsList).getByText("mimo:slack (sim_tool)")).toBeVisible();
  expect(within(itemsList).getByText("slack (app_library)")).toBeVisible();
  expect(
    screen.queryByText("Should never be rendered from ungrounded suggestions key"),
  ).not.toBeInTheDocument();

  const excluded = screen.getByRole("region", { name: "Excluded components" });
  expect(within(excluded).getByText("Analytics SDK")).toBeVisible();
  expect(within(excluded).getByText("analytics-sdk")).toBeVisible();
  expect(within(excluded).getByText("Marked out of scope")).toBeVisible();
  expect(within(excluded).getByText("telemetry")).toBeVisible();
  expect(fetchSpy).not.toHaveBeenCalled();
});

it.each([
  ["missing", {}],
  ["contradictory", { collector_count: 0, fidelity_counts: { simplified: 99 } }],
] as const)("counts in-scope collectors with %s server totals", (_, totals) => {
  const plan = samplePlan({
    ...totals,
    items: [
      { node_id: "orders", kind: "state_collector", fidelity: "", resolution: "extend_existing_fake" },
      { node_id: "products", kind: "state_collector", fidelity: "simplified", resolution: "extend_existing_fake" },
      { kind: "state_collector" },
    ],
    excluded_items: [{ node_id: "billing", kind: "state_collector" }],
  });
  render(<EvalPlannerConversion plan={plan} />);

  const summary = within(screen.getByRole("region", { name: "Conversion summary" }));
  expect(summary.getByText("In scope").parentElement).toHaveTextContent(/2 collectors$/);
  expect(summary.getByText("1 extended · 1 simplified · 2 collectors")).toBeVisible();
  expect(summary.getByText("Extend fake 2")).toBeVisible();
  expect(summary.getByText("Excluded").parentElement).toHaveTextContent(/^Excluded1$/);
  expect(screen.getByRole("button", { name: "All 2" })).toBeVisible();
  expect(screen.getByText("extended")).toBeVisible();
});

it("filters with native aria-pressed group honoring needs_agent_action without tablist", async () => {
  const user = userEvent.setup();
  render(<EvalPlannerConversion plan={samplePlan(sampleConversion())} />);

  expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  const filterGroup = screen.getByRole("group", { name: "Filter components" });
  const allBtn = within(filterGroup).getByRole("button", { name: /All/ });
  const gapsBtn = within(filterGroup).getByRole("button", { name: /Unresolved gaps/ });
  const matchedBtn = within(filterGroup).getByRole("button", { name: /Matched/ });

  expect(allBtn).toHaveAttribute("aria-pressed", "true");
  expect(gapsBtn).toHaveAttribute("aria-pressed", "false");
  expect(matchedBtn).toHaveAttribute("aria-pressed", "false");

  await user.click(gapsBtn);
  expect(gapsBtn).toHaveAttribute("aria-pressed", "true");
  expect(allBtn).toHaveAttribute("aria-pressed", "false");
  const gapList = screen.getByRole("list", { name: "Conversion components" });
  expect(within(gapList).getAllByRole("listitem")).toHaveLength(2);
  expect(within(gapList).getByText("Slack Notifications")).toBeVisible();
  expect(within(gapList).getByText("CRM Sync")).toBeVisible();
  expect(within(gapList).queryByText("Order Seed Collector")).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Excluded components" })).not.toBeInTheDocument();

  await user.click(matchedBtn);
  expect(matchedBtn).toHaveAttribute("aria-pressed", "true");
  const matchedList = screen.getByRole("list", { name: "Conversion components" });
  expect(within(matchedList).getAllByRole("listitem")).toHaveLength(4);
  expect(within(matchedList).getByText("Order Seed Collector")).toBeVisible();
  expect(within(matchedList).getByText("GitHub API")).toBeVisible();
  expect(within(matchedList).queryByText("Slack Notifications")).not.toBeInTheDocument();
  expect(within(matchedList).queryByText("CRM Sync")).not.toBeInTheDocument();
});

it("handles missing, unknown, prototype-named, and malformed conversion fields safely", async () => {
  const user = userEvent.setup();
  const plan = samplePlan({
    in_scope_count: 99,
    gap_count: 50,
    excluded_count: 10,
    counts: {
      toString: 99,
      constructor: 42,
      custom_tier: 1,
    },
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
        candidates: [{ id: "alt-1", tier: "custom_tier" }, null],
      },
      {
        node_id: "quiet-item",
        label: "Quiet Service",
        resolution: "custom_tier",
      },
    ],
    excluded_items: [null, {}, { node_id: "ex-1" }],
  });

  render(<EvalPlannerConversion plan={plan} />);

  expect(screen.getByText("5 conversion entries could not be displayed.")).toBeVisible();
  expect(screen.queryByText("Unknown component")).not.toBeInTheDocument();
  const summary = screen.getByRole("region", { name: "Conversion summary" });
  expect(within(summary).getByText("In scope").parentElement).toHaveTextContent("In scope2");
  expect(within(summary).getByText("Unresolved gaps").parentElement).toHaveTextContent("Unresolved gaps1");
  expect(within(summary).getByText("Matched").parentElement).toHaveTextContent("Matched1");
  expect(within(summary).getByText("Excluded").parentElement).toHaveTextContent("Excluded1");
  expect(within(summary).queryByText(/toString 99/)).not.toBeInTheDocument();
  expect(within(summary).queryByText(/constructor 42/)).not.toBeInTheDocument();
  expect(within(summary).getByText("constructor 1")).toBeVisible();
  expect(within(summary).getByText(/1 toString/)).toBeVisible();
  expect(within(summary).getByText(/1 extended/)).toBeVisible();
  expect(within(summary).getByText("custom_tier 1")).toBeVisible();

  const list = screen.getByRole("list", { name: "Conversion components" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(2);
  expect(within(list).getByText("proto-item")).toBeVisible();
  expect(within(list).getByText("constructor")).toBeVisible();
  expect(within(list).getByText("toString")).toBeVisible();
  expect(within(list).getByText("Valid wiring note")).toBeVisible();
  expect(within(list).getByText("valueOf")).toBeVisible();
  expect(within(list).getByText("Fallback note text")).toBeVisible();
  expect(within(list).getByText("alt-1 (custom_tier)")).toBeVisible();
  expect(within(list).getByText("Quiet Service")).toBeVisible();

  const excluded = screen.getByRole("region", { name: "Excluded components" });
  expect(within(excluded).getByText("ex-1")).toBeVisible();

  const filterGroup = screen.getByRole("group", { name: "Filter components" });
  await user.click(within(filterGroup).getByRole("button", { name: /Unresolved gaps/ }));
  const filtered = screen.getByRole("list", { name: "Conversion components" });
  expect(within(filtered).getAllByRole("listitem")).toHaveLength(1);
  expect(within(filtered).getByText("proto-item")).toBeVisible();
});

it("wires recompute and open-brief callbacks and respects busy state", async () => {
  const user = userEvent.setup();
  const onRecompute = vi.fn();
  const onOpenBrief = vi.fn();

  const { rerender } = render(
    <EvalPlannerConversion
      plan={samplePlan(sampleConversion())}
      onRecompute={onRecompute}
      onOpenBrief={onOpenBrief}
    />,
  );

  await user.click(screen.getByRole("button", { name: "Recompute conversion" }));
  await user.click(screen.getByRole("button", { name: "Open brief" }));
  expect(onRecompute).toHaveBeenCalledTimes(1);
  expect(onOpenBrief).toHaveBeenCalledTimes(1);

  rerender(
    <EvalPlannerConversion
      plan={samplePlan(sampleConversion())}
      onRecompute={onRecompute}
      onOpenBrief={onOpenBrief}
      busy
    />,
  );

  const busyButton = screen.getByRole("button", { name: "Recomputing…" });
  expect(busyButton).toBeDisabled();
  await user.click(busyButton);
  expect(onRecompute).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole("button", { name: "Open brief" }));
  expect(onOpenBrief).toHaveBeenCalledTimes(2);
});

it("renders empty states for missing conversion, empty items, and empty filter results", async () => {
  const user = userEvent.setup();
  const onRecompute = vi.fn();

  const { rerender } = render(
    <EvalPlannerConversion plan={samplePlan(null)} onRecompute={onRecompute} />,
  );

  expect(screen.getByText("No conversion computed yet.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Open brief" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Recompute conversion" }));
  expect(onRecompute).toHaveBeenCalledTimes(1);

  rerender(
    <EvalPlannerConversion
      plan={samplePlan({ items: [], excluded_items: [] })}
    />,
  );

  expect(screen.getByText("No in-scope components.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Recompute conversion" })).not.toBeInTheDocument();

  const filterGroup = screen.getByRole("group", { name: "Filter components" });
  await user.click(within(filterGroup).getByRole("button", { name: /Unresolved gaps/ }));
  expect(screen.getByText("No components match this filter.")).toBeVisible();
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

it("keeps unreadable gap data out of matches unless the action flag settles the row", async () => {
  const user = userEvent.setup();
  const plan = samplePlan({
    items: [
      { node_id: "billing", gaps: "Review API" },
      { node_id: "orders", missing_methods: null },
      { node_id: "catalog", gaps: [null, " "] },
      { node_id: "storage", gaps: {}, missing_methods: ["put"] },
      { node_id: "queue", gaps: ["Retry failed deliveries"], missing_methods: {} },
      { node_id: "search", needs_agent_action: true, gaps: null },
      { node_id: "cache", needs_agent_action: false, gaps: ["Optional"], missing_methods: null },
      { node_id: "db", gaps: [], missing_methods: [] },
      { node_id: "worker" },
    ],
  });
  render(<EvalPlannerConversion plan={plan} />);

  expect(screen.getByText("3 conversion entries could not be displayed.")).toBeVisible();
  const summary = within(screen.getByRole("region", { name: "Conversion summary" }));
  expect(summary.getByText("In scope").parentElement).toHaveTextContent("In scope6");
  expect(summary.getByText("Unresolved gaps").parentElement).toHaveTextContent("Unresolved gaps3");
  expect(summary.getByText("Matched").parentElement).toHaveTextContent("Matched3");
  expect(screen.queryByText(/^(billing|orders|catalog)$/)).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Unresolved gaps 3" }));
  expect(screen.getByText("put")).toBeVisible();
  expect(screen.getByText("Retry failed deliveries")).toBeVisible();
  expect(screen.getByText("search")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Matched 3" }));
  expect(screen.getByText("cache")).toBeVisible();
  expect(screen.getByText("db")).toBeVisible();
  expect(screen.getByText("worker")).toBeVisible();
});
