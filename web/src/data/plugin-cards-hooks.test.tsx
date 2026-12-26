import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { clearPendingWrites, PENDING_WRITE_MS, pendingWrites } from "@/lib/pending-writes";

import { holdHarborSave, holdPluginSave, usePluginCards } from "./plugin-cards-hooks";
import * as api from "./plugin-settings-client";

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPluginCards: /** Zero off: no answer. */ () => undefined,
  useZeroPluginPicks: /** Zero off: no answer. */ () => undefined,
  useZeroPluginSettings: /** Zero off: no answer. */ () => undefined,
  useZeroPluginRoleSettings: /** Zero off: no answer. */ () => undefined,
}));

/** A card as a save answers it. */
const card = (plugin: string): api.PluginSettings => ({
  plugin, title: plugin, version: "0.1.0", description: "A plugin.", launch: "everyone", clis: ["codex"], roles: [],
  agent: "codex", model: "m", credentialId: null, agentOptions: {}, pickedModel: "m", updatedAt: null,
});

afterEach(() => {
  clearPendingWrites();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("lets go of a save once the replica answers without its card", () => {
  holdPluginSave("me", card("run-analysis"), 1);
  const [write] = pendingWrites("plugin-cards:me");

  expect(write.matches([card("task-qa")])).toBe(true);
  expect(write.matches(undefined)).toBe(false);
});

it("holds a save that changes only a pick's route, on a card, a role and Harbor checks", () => {
  const role: api.PluginRole = { role: "triage", clis: ["codex"], agent: "codex", model: "m", credentialId: null, agentOptions: {}, pickedModel: "m" };
  const direct = { ...card("run-analysis"), roles: [role] };
  const harbor: api.HarborChecksPick = { ...direct, launch: "everyone" };
  holdPluginSave("card", { ...direct, gateway: "litellm" }, 1);
  holdPluginSave("role", { ...direct, roles: [{ ...role, gateway: "litellm" }] }, 1);
  holdHarborSave("harbor", { ...harbor, gateway: "litellm" }, 1);

  expect(pendingWrites("plugin-cards:card")[0].matches([direct])).toBe(false);
  expect(pendingWrites("plugin-cards:role")[0].matches([direct])).toBe(false);
  expect(pendingWrites("harbor-checks-pick:harbor")[0].matches(harbor)).toBe(false);
});

it("asks REST nothing for a disabled read, though a save's one shot has ended", async () => {
  vi.useFakeTimers();
  const listed = vi.spyOn(api, "fetchOwnPluginPicks").mockResolvedValue([]);
  holdPluginSave("dev-contributor", card("run-analysis"), 1);
  act(() => vi.advanceTimersByTime(PENDING_WRITE_MS));
  const client = new QueryClient();

  renderHook(() => usePluginCards(false), {
    wrapper: /** One fresh query cache. */ ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });

  expect(listed).not.toHaveBeenCalled();
});

it("holds a service clear until the replica drops the slot row", () => {
  const stale = { ...card("workflow-refinement"), serviceCredentialPicks: { linear: null } };
  const saved = { ...stale, serviceCredentialPicks: {} };
  holdPluginSave("me", saved, 1);
  const [write] = pendingWrites("plugin-cards:me");

  expect(write.matches([stale])).toBe(false);
  expect(write.matches([saved])).toBe(true);
});
