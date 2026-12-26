import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { AgentRosterEntry, ModelEndpoint, RunTargetSelection } from "@/contracts";
import type { SeatPick } from "@/data/team-plans-client";

import { CREDENTIAL_ID, model, openRouterAgent, selectorRoster } from "./agent-selector.test-support";
import { TeamSeatPicker } from "./team-seat-picker";

/** A harness with one saved OpenRouter key, as `GET /agents` sends it: bare ids, no model objects. */
function keyed(name: string, choices = ["aion-labs/aion-2.0"], truncated = false): AgentRosterEntry {
  return {
    ...openRouterAgent(name, []),
    credentialProvider: undefined,
    satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined,
    modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
    modelRoutes: [{ provider: "openrouter", credentialId: CREDENTIAL_ID, credentialLabel: "Mine", gateway: "litellm",
      catalog: { state: "gateway_proven", choices, freshness: "fresh", truncated } }],
  };
}

/** One server of the viewer's, serving a single model under *alias*. */
function server(id: string, label: string, alias: string): ModelEndpoint {
  return { id, label, access: "relay", serverKind: "unsloth_studio", hasUpstreamKey: true, anthropicDialect: true,
    status: "connected", createdAt: "2026-12-24T10:00:00Z", models: [{ gatewayAlias: alias } as ModelEndpoint["models"][number]] };
}
const SERVERS = [server("one", "studio box", "sh-1a2b3c4d-qwen"), server("two", "spare box", "sh-9f8e7d6c-qwen")];
/** A harness both of those servers can run. */
const hosted: AgentRosterEntry = {
  ...keyed("hosted"),
  launchOptions: [{ name: "reasoning_effort", kind: "enum", source: "cli_flag",
    catalogField: "efforts", choices: ["low", "high"], gatewayProviders: ["self_hosted"] }],
  routing: { ...keyed("hosted").routing, selfHostedSmokeProven: true },
  selfHostedModels: { state: "gateway_proven", freshness: "fresh", choices: SERVERS.map((item) => item.models[0]!.gatewayAlias),
    models: SERVERS.map(({ models: [served] }, index) => ({ ...model(served!.gatewayAlias, { free: true }),
      provider: "self_hosted", efforts: index ? [] : ["high"], harborModelName: `openai/${served!.gatewayAlias}` })) },
};

// `cut` has a roster page that ends before the key's second model.
const roster = selectorRoster([keyed("goose"), keyed("codex"), keyed("cut", ["aion-labs/aion-2.0"], true), hosted]);
vi.mock("@/data/hooks", () => ({
  usePickerRoster: () => ({ ...roster, verdicts: roster.agents, loadAgentModels: roster.onLoadAgentModels,
    rowErrors: new Map(), unreadable: [], isPending: false, isError: false }),
}));
vi.mock("@/data/agent-catalog-hooks", () => ({ useAgentCatalog: () => ({}) }));
vi.mock("@/data/client", async (original) => ({
  ...(await original<object>()),
  fetchCredentialModels: async () => ({
    items: [model("aion-labs/aion-2.0"), model("z-ai/glm")], total: 2, freshness: "fresh",
  }),
  searchOpenRouterModels: async () => ({ items: [], total: 0, freshness: "fresh" }),
}));

afterEach(cleanup);

/** Show the picker on a saved-key pick, holding what it emits as the planner does. */
function show(harness: string, providerModelId: string) {
  const change = vi.fn<(pick?: SeatPick) => void>();
  const first: RunTargetSelection = { harness, providerModelId, gateway: "litellm",
    credentialId: CREDENTIAL_ID, credentialSource: "byo_api_key" };
  /** The planner keeps the seat's pick between changes. */
  function Seat() {
    const [pick, setPick] = useState<SeatPick | undefined>(first);
    return <TeamSeatPicker user="dev" credentials={[]} endpoints={SERVERS} vaultError={false} pick={pick}
      change={(next) => { change(next); setPick(next); }} />;
  }
  render(<Seat />);
  return change;
}

/** The card's model status, once the key's own listing has named the model. */
async function listed(harness: string, id: string) {
  const status = () => screen.getByRole("status", { name: `${harness} model selection` });
  await waitFor(() => expect(status()).toHaveTextContent(`Display ${id}`));
  return status();
}

it("keeps the openrouter/ model a harness switch fills from a saved key offered", async () => {
  const change = show("goose", "aion-labs/aion-2.0");
  await listed("goose", "aion-labs/aion-2.0");

  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");

  expect(change.mock.lastCall?.[0]).toMatchObject({ harness: "codex", providerModelId: "openrouter/aion-labs/aion-2.0" });
  expect(await listed("codex", "aion-labs/aion-2.0")).toHaveTextContent("✓ Selected model");
});

it("offers one model on two of the viewer's servers under each server's name", async () => {
  const change = show("hosted", "aion-labs/aion-2.0");
  const route = await screen.findByRole("combobox", { name: "hosted route" });

  await userEvent.selectOptions(route, "Unsloth Studio · spare box");

  expect(change.mock.lastCall?.[0]).toEqual({ harness: "hosted", providerModelId: "sh-9f8e7d6c-qwen", gateway: "litellm" });
  await userEvent.selectOptions(route, "Unsloth Studio · studio box");
  expect(change.mock.lastCall?.[0]).toMatchObject({ providerModelId: "sh-1a2b3c4d-qwen" });
});

it("sends the selected server's effort and resets it on a server change", async () => {
  const change = show("hosted", "aion-labs/aion-2.0");
  const route = await screen.findByRole("combobox", { name: "hosted route" });
  await userEvent.selectOptions(route, "Unsloth Studio · studio box");
  const level = screen.getByLabelText("hosted reasoning effort");
  expect(level).toHaveDisplayValue("Harness default");
  await userEvent.selectOptions(level, "high");
  expect(change.mock.lastCall?.[0]).toEqual({ harness: "hosted", providerModelId: "sh-1a2b3c4d-qwen",
    gateway: "litellm", options: { reasoning_effort: "high" } });
  await userEvent.selectOptions(route, "Unsloth Studio · spare box");
  expect(screen.queryByLabelText("hosted reasoning effort")).toBeNull();
  expect(change.mock.lastCall?.[0]).not.toHaveProperty("options");
});

it("does not mark a model the key lists past the roster's cut page", async () => {
  show("cut", "z-ai/glm");

  expect(await listed("cut", "z-ai/glm")).toHaveTextContent("✓ Selected model");
});

it("still marks a model the key's list lacks", async () => {
  show("goose", "openrouter/gone/model");
  // The route's rows are drawn once the key's listing has been read.
  await screen.findByRole("option", { name: /Display z-ai\/glm/ });

  expect(screen.getByRole("status", { name: "goose model selection" })).toHaveTextContent("Selected model — not offered");
});

it("keeps service, compute, and admin credentials out of the authored seat picker even when options are missing", async () => {
  const user = userEvent.setup();
  const base = {
    fingerprint: "meta",
    hint: "…safe",
    credentialSource: "byo_api_key" as const,
    health: "unknown" as const,
    usable: true,
    isDefault: false,
    createdAt: "2026-12-26T00:00:00Z",
  };
  render(
    <TeamSeatPicker
      user="dev"
      credentials={[
        { ...base, id: "openai-1", provider: "openai", kind: "api_key", label: "openai_key" },
        { ...base, id: "linear-1", provider: "linear", kind: "api_key", label: "linear_key" },
        { ...base, id: "hf-1", provider: "huggingface", kind: "api_key", label: "hf_key" },
        { ...base, id: "admin-1", provider: "openai", kind: "admin_key", label: "admin_key", usable: false },
      ]}
      endpoints={[]}
      vaultError={false}
      change={vi.fn()}
    />,
  );

  await user.click(screen.getByRole("button", { name: "Keep task harness" }));
  const select = screen.getByRole("combobox", { name: "Credential" });
  const labels = Array.from(select.querySelectorAll("option")).map((o) => o.textContent);
  expect(labels).toContain("openai_key · OpenAI · API key");
  expect(labels.some((text) => text?.includes("linear_key"))).toBe(false);
  expect(labels.some((text) => text?.includes("hf_key"))).toBe(false);
  expect(labels.some((text) => text?.includes("admin_key"))).toBe(false);
});

it("excludes Linear even when stale options mark it as multiple, and excludes future server-only service providers", async () => {
  const user = userEvent.setup();
  const base = {
    fingerprint: "meta",
    hint: "…safe",
    credentialSource: "byo_api_key" as const,
    health: "unknown" as const,
    usable: true,
    isDefault: false,
    createdAt: "2026-12-26T00:00:00Z",
  };
  render(
    <TeamSeatPicker
      user="dev"
      credentials={[
        { ...base, id: "openai-1", provider: "openai", kind: "api_key", label: "openai_key" },
        { ...base, id: "linear-1", provider: "linear", kind: "api_key", label: "linear_key" },
        { ...base, id: "jira-1", provider: "jira", kind: "api_key", label: "jira_key" },
      ]}
      credentialOptions={[
        { provider: "openai", label: "OpenAI", kinds: ["api_key"], delivery: "native" },
        { provider: "linear", label: "Linear", kinds: ["api_key"], delivery: "multiple" },
        { provider: "jira", label: "Jira", kinds: ["api_key"], delivery: "service" },
      ]}
      endpoints={[]}
      vaultError={false}
      change={vi.fn()}
    />,
  );

  await user.click(screen.getByRole("button", { name: "Keep task harness" }));
  const select = screen.getByRole("combobox", { name: "Credential" });
  const labels = Array.from(select.querySelectorAll("option")).map((o) => o.textContent);
  expect(labels).toContain("openai_key · OpenAI · API key");
  expect(labels.some((text) => text?.includes("linear_key"))).toBe(false);
  expect(labels.some((text) => text?.includes("jira_key"))).toBe(false);
});
