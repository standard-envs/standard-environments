import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { onlineManager } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { model, openRouterAgent } from "@/components/agent-selector.test-support";
import { LoopModelCombobox } from "@/components/loop-model-combobox";
import { key, login, offerModels } from "@/components/loop-model-combobox.test-support";
import * as api from "@/data/client";
import type { CredentialRead } from "@/data/refinement-client";
import { stubAgentRoster } from "@/data/roster.test-support";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

beforeEach(installFakeEventSource);
afterEach(() => {
  onlineManager.setOnline(true);
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** Display the current selection with a built-in model and an independent account list. */
function Picker({ credentials, cli = "codex" }: { credentials: CredentialRead[]; cli?: string }) {
  const [choice, setChoice] = useState({ model: "initial", effort: "high", active: login.credential_id });
  return (
    <LoopModelCombobox
      userId="alice" cli={cli} credentials={credentials} models={[{ value: "initial", efforts: ["low", "high"] }]}
      {...choice} onEffort={(effort) => setChoice({ ...choice, effort })}
      onModel={(model, levels, id) => setChoice({
        model, effort: levels.includes(choice.effort) ? choice.effort : "", active: id ?? choice.active,
      })}
    >
      {(model, effort) => <>{model}{effort}<output>{choice.active} {choice.effort || "unset"}</output></>}
    </LoopModelCombobox>
  );
}

it("scopes an empty query to the active credential and searches all credentials when typing", async () => {
  render(<Picker credentials={offerModels().credentials} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ })).toBeVisible();
  expect(screen.getByRole("option", { name: "initial" })).toBeVisible();
  expect(screen.queryByRole("group", { name: /Lab/ })).toBeNull();
  expect(screen.queryByRole("option", { name: "deepseek-v4-pro" })).toBeNull();
  expect(screen.getByRole("combobox", { name: "Credential filter" })).toHaveValue(login.credential_id);
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "deepseek" } });
  expect(await screen.findByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
  expect(screen.getByRole("group", { name: /Lab/ })).toBeVisible();
});

it("matches credential labels and provider names while searching", async () => {
  render(<Picker credentials={offerModels().credentials} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  await screen.findByRole("option", { name: /gpt-6\.2-sol/ });
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "Lab" } });
  expect(await screen.findByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
  expect(screen.queryByRole("option", { name: /gpt-6\.2-sol/ })).toBeNull();
  expect(screen.getByRole("group", { name: /Lab/ })).toBeVisible();
  fireEvent.change(search, { target: { value: "openai" } });
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ })).toBeVisible();
  expect(screen.queryByRole("option", { name: "deepseek-v4-pro" })).toBeNull();
  expect(screen.getByRole("group", { name: /Personal/ })).toBeVisible();
});

it("does not match credential kind words while searching", async () => {
  render(<Picker credentials={offerModels().credentials} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  await screen.findByRole("option", { name: /gpt-6\.2-sol/ });
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "deepseek" } });
  expect(await screen.findByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
  fireEvent.change(search, { target: { value: "key" } });
  expect(screen.queryByRole("option", { name: "deepseek-v4-pro" })).toBeNull();
  expect(await screen.findByText("No models match.")).toBeVisible();
});

it("switches the credential filter and pins it until the popover closes", async () => {
  render(<Picker credentials={offerModels().credentials} />, { wrapper: liveWrapper().Wrapper });
  const trigger = screen.getByRole("button", { name: "Model: initial" });
  fireEvent.click(trigger);
  await screen.findByRole("option", { name: /gpt-6\.2-sol/ });
  const filter = screen.getByRole("combobox", { name: "Credential filter" });
  const search = screen.getByRole("searchbox");
  fireEvent.change(filter, { target: { value: key.credential_id } });
  expect(await screen.findByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
  expect(screen.queryByRole("option", { name: /gpt-6\.2-sol/ })).toBeNull();
  fireEvent.change(search, { target: { value: "openai" } });
  expect(screen.queryByRole("option", { name: /gpt-6\.2-sol/ })).toBeNull();
  fireEvent.change(search, { target: { value: "" } });
  fireEvent.change(filter, { target: { value: "all" } });
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ })).toBeVisible();
  expect(screen.getByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
  fireEvent.change(filter, { target: { value: key.credential_id } });
  fireEvent.keyDown(search, { key: "Escape" });
  fireEvent.click(trigger);
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ })).toBeVisible();
  expect(screen.queryByRole("option", { name: "deepseek-v4-pro" })).toBeNull();
  expect(screen.getByRole("combobox", { name: "Credential filter" })).toHaveValue(login.credential_id);
});

it("falls back to available groups when the active credential has no models", async () => {
  const offered = offerModels();
  vi.mocked(api.fetchCredentialModels).mockResolvedValue({ freshness: "unavailable", total: 0, items: [] });
  render(
    <LoopModelCombobox
      userId="alice" cli="codex" credentials={offered.credentials} active={key.credential_id}
      models={[{ value: "initial", efforts: ["high"] }]} model="initial" effort="high"
      onModel={vi.fn()} onEffort={vi.fn()}
    >
      {(model, effort) => <>{model}{effort}</>}
    </LoopModelCombobox>, { wrapper: liveWrapper().Wrapper },
  );
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ })).toBeVisible();
  expect(screen.getByRole("option", { name: "initial" })).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Credential filter" })).toHaveValue("all");
});

it("shows a status message when no credential or built-in model is available", async () => {
  const offered = offerModels();
  stubAgentRoster({ items: [openRouterAgent("codex", [])] });
  vi.mocked(api.fetchCredentialModels).mockResolvedValue({ freshness: "unavailable", total: 0, items: [] });
  render(
    <LoopModelCombobox
      userId="alice" cli="codex" credentials={offered.credentials} active={key.credential_id}
      models={[]} model="" effort="" onModel={vi.fn()} onEffort={vi.fn()}
    >
      {(model, effort) => <>{model}{effort}</>}
    </LoopModelCombobox>, { wrapper: liveWrapper().Wrapper },
  );
  fireEvent.click(screen.getByRole("button", { name: "Model: Choose a model" }));
  expect(await screen.findByRole("status")).toHaveTextContent("No models available.");
});

it("keeps the active sign-in first and selects the filtered key by keyboard without repeating its model id", async () => {
  render(<Picker credentials={offerModels().credentials} />, { wrapper: liveWrapper().Wrapper });
  const button = screen.getByRole("button", { name: "Model: initial" });
  fireEvent.keyDown(button, { key: "ArrowDown" });
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ })).toBeVisible();
  expect(screen.getAllByRole("group")[0]).toHaveAccessibleName(/Personal.*active/);
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "DEEP" } });
  const result = await screen.findByRole("option", { name: "deepseek-v4-pro" });
  expect(result).toHaveTextContent(/^deepseek-v4-pro$/);
  expect(screen.getAllByRole("option").filter((row) => row.closest('[role="listbox"]'))).toEqual([result]);
  fireEvent.keyDown(search, { key: "Enter" });
  expect(button).toHaveFocus();
  expect(button).toHaveTextContent("deepseek-v4-pro");
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id + " unset");
  expect(screen.getByRole("combobox", { name: "Effort" })).toHaveTextContent("low");
});

it("checks active and split keys before opening and loads other lists only in the open menu", async () => {
  const { client, Wrapper } = liveWrapper();
  const planner = { ...key, credential_id: login.credential_id, label: "Planner key" };
  const idle = { ...key, credential_id: "f0000000-0000-4000-8000-000000000009", label: "Other key" };
  stubAgentRoster({ items: [openRouterAgent("codex", [])] });
  vi.spyOn(api, "fetchCredentialModels").mockImplementation(async (id) => ({
    freshness: "fresh", total: 1, items: [{ ...model(id === idle.credential_id ? "other" : "saved"), efforts: ["low"] }],
  }));
  render(
    <LoopModelCombobox
      userId="alice" cli="codex" credentials={[idle, planner, key]} active={key.credential_id}
      rolesToCheck={[{ label: "Planner", active: planner.credential_id }]} models={[]} model="saved" effort=""
      onModel={vi.fn()} onEffort={vi.fn()}
    >
      {(model, effort) => <>{model}{effort}</>}
    </LoopModelCombobox>, { wrapper: Wrapper },
  );
  await screen.findByRole("option", { name: "low" });
  const cache = ["loop-models", "alice"];
  expect(client.getQueryData([...cache, planner.credential_id])).toBeDefined();
  expect(client.getQueryData([...cache, idle.credential_id])).toBeUndefined();
  fireEvent.keyDown(screen.getByRole("button", { name: "Model: saved" }), { key: "ArrowDown" });
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "other" } });
  expect(await screen.findByRole("option", { name: /Display other/ })).toBeVisible();
  fireEvent.keyDown(screen.getByRole("searchbox"), { key: "Escape" });
  await act(async () => client.invalidateQueries({ queryKey: cache }));
  expect(client.getQueryState([...cache, idle.credential_id])?.isInvalidated).toBe(true);
  expect(client.getQueryState([...cache, planner.credential_id])?.isInvalidated).toBe(false);
});

it.each([401, 403, 404])("keeps a key’s models through an outage but hides them after a %i until recovery", async (status) => {
  const { client, Wrapper } = liveWrapper();
  const { credentials } = offerModels();
  const { rerender } = render(<Picker credentials={credentials} />, { wrapper: Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  const name = "deepseek-v4-pro";
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "deepseek" } });
  await screen.findByRole("option", { name });
  /** Deliver the next account response while the menu stays open. */
  const refresh = async (code?: number) => {
    if (code) vi.mocked(api.fetchCredentialModels).mockRejectedValueOnce(new api.ApiRequestError("Unavailable", code));
    await act(async () => client.invalidateQueries({ queryKey: ["loop-models", "alice", key.credential_id] }));
  };
  await refresh(503);
  const warning = "Some model lists could not be loaded.";
  expect(await screen.findByText(warning)).toBeVisible();
  expect(screen.queryByRole("option", { name })).toBeVisible();
  await refresh(status);
  await waitFor(() => expect(screen.queryByRole("option", { name })).toBeNull(), { timeout: 400 });
  await refresh(503);
  rerender(<Picker credentials={[...credentials]} />);
  expect(screen.getByRole("searchbox")).toBeVisible();
  expect(screen.queryByRole("option", { name })).toBeNull();
  await refresh();
  fireEvent.click(await screen.findByRole("option", { name }));
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id);
  expect(screen.queryByText(warning)).toBeNull();
});

it("searches each OpenRouter key’s own list beyond the embedded roster page", async () => {
  const keys = [login, key].map((item) => ({ ...item, provider: "openrouter", kind: "api_key" }));
  const row = openRouterAgent("codex", []);
  stubAgentRoster({ items: [{
    ...row, credentialProvider: "openai", satisfyingCredentialId: undefined,
    modelRoutes: keys.map(({ credential_id }) => ({
      credentialId: credential_id, provider: "openrouter", gateway: "litellm",
      catalog: { state: "gateway_proven", choices: ["vendor/first"], freshness: "fresh", truncated: true },
    })),
  }] });
  vi.spyOn(api, "fetchCredentialModels").mockImplementation(async (id) => ({
    freshness: "fresh", total: 3, items: [
      model("vendor/first"), model(id === key.credential_id ? "vendor/lab" : "vendor/home"), model("vendor/gone", { available: false }),
    ],
  }));
  render(<Picker credentials={keys} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  await screen.findAllByRole("option", { name: /vendor\/first/ });
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "vendor" } });
  const lab = within(screen.getByRole("group", { name: /Lab/ }));
  await waitFor(() => expect(lab.queryByRole("option", { name: /vendor\/lab/ })).toBeVisible(), { timeout: 400 });
  expect(screen.queryAllByRole("option", { name: /vendor\/gone/ })).toHaveLength(0);
  expect(lab.queryByRole("option", { name: /vendor\/home/ })).toBeNull();
  expect(screen.getAllByRole("option", { name: /vendor\/home/ })).toHaveLength(1);
  fireEvent.click(lab.getByRole("option", { name: /vendor\/lab/ }));
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id);
});

it("shows loading until the OpenRouter account list can answer the search", async () => {
  const router = { ...key, provider: "openrouter" };
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.fetchCredentialModels>>>();
  vi.spyOn(api, "fetchCredentialModels").mockReturnValue(pending.promise);
  render(<Picker credentials={[router]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "vendor/later" } });
  const dialog = within(screen.getByRole("dialog", { name: "Model choices" }));
  expect(dialog.getByRole("status")).toHaveTextContent("Loading models…");
  expect(within(dialog.getByRole("listbox")).queryByRole("status")).toBeNull();

  await act(async () => pending.resolve({
    freshness: "fresh", total: 2, items: [model("vendor/first"), model("vendor/later")],
  }));
  expect(await screen.findByRole("option", { name: /vendor\/later/ })).toBeVisible();
  expect(screen.queryByText("Loading models…")).toBeNull();
});

it("filters the full OpenRouter account list immediately by display name and id", async () => {
  const router = { ...key, provider: "openrouter" };
  const row = openRouterAgent("codex", [model("vendor/first")], key.credential_id);
  stubAgentRoster({ items: [{ ...row, modelCatalog: { ...row.modelCatalog, truncated: true, providerTotal: 3 } }] });
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({
    freshness: "fresh", total: 3, items: [model("vendor/first"), ...[0, 1].map((i) => ({
      ...model(`vendor/needle-${i}`), displayName: "A friendly name",
    }))],
  });
  render(<Picker credentials={[router]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  expect(await screen.findByRole("option", { name: /vendor\/first/ })).toBeVisible();
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "FRIENDLY" } });
  expect(screen.queryAllByRole("option", { name: /A friendly name/ })).toHaveLength(2);
  expect(screen.queryByRole("option", { name: /vendor\/first/ })).toBeNull();
  fireEvent.change(search, { target: { value: "needle-1" } });
  expect(screen.queryByRole("option", { name: /vendor\/needle-0/ })).toBeNull();
  fireEvent.click(screen.getByRole("option", { name: "vendor/needle-1 A friendly name" }));
  expect(screen.getByRole("button", { name: "Model: vendor/needle-1" })).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id + " high");
  expect(screen.getByRole("option", { name: "minimal" })).toBeVisible();
  expect(screen.getByRole("option", { name: "none" })).toBeVisible();
});

it("keeps effort editable when a saved OpenRouter model is beyond the embedded page", async () => {
  const row = openRouterAgent("codex", [model("vendor/first")], key.credential_id);
  stubAgentRoster({ items: [{ ...row, modelCatalog: { ...row.modelCatalog, truncated: true, providerTotal: 3 } }] });
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({
    freshness: "fresh", total: 2, items: [model("vendor/first"), model("vendor/later")],
  });
  render(
    <LoopModelCombobox
      userId="alice" cli="codex" credentials={[{ ...key, provider: "openrouter" }]} active={key.credential_id}
      models={[{ value: "gpt-6.2-sol", efforts: ["low", "high"] }]} model="vendor/later" effort="high"
      onModel={vi.fn()} onEffort={vi.fn()}
    >
      {(model, effort) => <>{model}{effort}</>}
    </LoopModelCombobox>, { wrapper: liveWrapper().Wrapper },
  );
  fireEvent.click(screen.getByRole("button", { name: "Model: vendor/later" }));
  await screen.findByRole("option", { name: /vendor\/first/ });
  expect(screen.getByRole("combobox", { name: "Effort" })).toHaveValue("high");
  expect(screen.queryByRole("option", { name: "low" })).toBeVisible();
});

it("keeps an OpenRouter model selectable under both keys and uses the chosen group", async () => {
  const row = openRouterAgent("codex", [model("vendor/first")]);
  stubAgentRoster({ items: [{ ...row, modelCatalog: { ...row.modelCatalog, truncated: true } }] });
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({
    freshness: "fresh", total: 2, items: [model("vendor/first"), model("vendor/shared")],
  });
  const routers = [login, key].map((item) => ({ ...item, provider: "openrouter", kind: "api_key" }));
  render(<Picker credentials={routers} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "shared" } });
  await waitFor(() => expect(screen.queryAllByRole("option", { name: /vendor\/shared/ })).toHaveLength(2), { timeout: 400 });
  fireEvent.click(within(screen.getByRole("group", { name: /Lab/ })).getByRole("option", { name: /vendor\/shared/ }));
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id);
  expect(screen.getByRole("button", { name: "Model: vendor/shared" })).toBeVisible();
});

it("disambiguates credentials that share a label in the filter and groups", async () => {
  offerModels();
  const first = { ...key, credential_id: "11111111-1111-4111-8111-111111111111", label: "Work" };
  const second = { ...key, credential_id: "22222222-2222-4222-8222-222222222222", label: "Work" };
  render(<Picker credentials={[first, second]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  const filter = screen.getByRole("combobox", { name: "Credential filter" });
  expect(within(filter).getByRole("option", { name: /Work · DeepSeek API key · 11111111/ })).toBeVisible();
  expect(within(filter).getByRole("option", { name: /Work · DeepSeek API key · 22222222/ })).toBeVisible();
  expect(await screen.findByRole("group", { name: /Work · DeepSeek API key · 11111111/ })).toBeVisible();
  expect(screen.getByRole("group", { name: /Work · DeepSeek API key · 22222222/ })).toBeVisible();
});

it.each([1, 2])("keeps a missing pin recoverable with %i remaining credentials", async (remainingCount) => {
  const offered = offerModels();
  const other = { ...key, credential_id: "f0000000-0000-4000-8000-000000000009", label: "Other" };
  const remaining = [login, other].slice(0, remainingCount);
  const { rerender } = render(<Picker credentials={[...offered.credentials, ...remaining.slice(1)]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  await screen.findByRole("option", { name: /gpt-6\.2-sol/ });
  fireEvent.change(screen.getByRole("combobox", { name: "Credential filter" }), { target: { value: key.credential_id } });
  expect(await screen.findByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
  rerender(<Picker credentials={remaining} />);
  const filter = screen.getByRole("combobox", { name: "Credential filter" });
  expect(filter).toHaveValue(key.credential_id);
  expect(within(filter).getByRole("option", { name: "Credential no longer offered" })).toBeDisabled();
  expect(screen.queryByRole("option", { name: /gpt-6\.2-sol/ })).toBeNull();
  fireEvent.change(filter, { target: { value: "all" } });
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ }, { timeout: 400 })).toBeVisible();
  expect(screen.queryByRole("option", { name: "Credential no longer offered" })).toBeNull();
});

it("shows a loading status while a scoped read is pending and no rows match", async () => {
  const offered = offerModels();
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.fetchCredentialModels>>>();
  vi.mocked(api.fetchCredentialModels).mockImplementation(() => pending.promise);
  render(
    <LoopModelCombobox
      userId="alice" cli="codex" credentials={offered.credentials} active={key.credential_id}
      models={[]} model="" effort="" onModel={vi.fn()} onEffort={vi.fn()}
    >
      {(model, effort) => <>{model}{effort}</>}
    </LoopModelCombobox>, { wrapper: liveWrapper().Wrapper },
  );
  fireEvent.click(screen.getByRole("button", { name: "Model: Choose a model" }));
  expect(screen.getByText("Loading models…")).toBeVisible();
});

it("clears and disables effort for an unfolded Antigravity slug", async () => {
  const slug = "gemini-4-neon-xhigh";
  const native = openRouterAgent("antigravity-cli", [model(slug)]);
  stubAgentRoster({ items: [{ ...native, credentialProvider: "antigravity", credentialKinds: ["oauth_subscription"],
    satisfyingCredentialSource: "byo_oauth" }] });
  render(<Picker cli="agy" credentials={[{ ...login, provider: "antigravity" }]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  fireEvent.click(await screen.findByRole("option", { name: /gemini-4-neon-xhigh/ }));
  expect(screen.getByRole("combobox", { name: "Effort" })).toBeDisabled();
  expect(screen.getByRole("combobox", { name: "Effort" })).toHaveDisplayValue("Included in model name");
  expect(screen.getByRole("status")).toHaveTextContent("unset");
});

it("keeps focus and arrow keys on the credential filter while open", async () => {
  render(<Picker credentials={offerModels().credentials} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  await screen.findByRole("option", { name: /gpt-6\.2-sol/ });
  const filter = screen.getByRole("combobox", { name: "Credential filter" });
  filter.focus();
  fireEvent.change(filter, { target: { value: key.credential_id } });
  expect(filter).toHaveFocus();
  fireEvent.keyDown(filter, { key: "ArrowDown" });
  expect(filter).toHaveFocus();
  fireEvent.keyDown(filter, { key: "L" });
  expect(filter).toHaveFocus();
});

it("keeps the active credential scope while its list is still loading", async () => {
  const offered = offerModels();
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.fetchCredentialModels>>>();
  vi.mocked(api.fetchCredentialModels).mockImplementation(() => pending.promise);
  render(
    <LoopModelCombobox
      userId="alice" cli="codex" credentials={offered.credentials} active={key.credential_id}
      models={[{ value: "initial", efforts: ["high"] }]} model="initial" effort="high"
      onModel={vi.fn()} onEffort={vi.fn()}
    >
      {(model, effort) => <>{model}{effort}</>}
    </LoopModelCombobox>, { wrapper: liveWrapper().Wrapper },
  );
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  const filter = screen.getByRole("combobox", { name: "Credential filter" });
  expect(filter).toHaveValue(key.credential_id);
  expect(screen.getByRole("option", { name: "initial" })).toBeVisible();
  expect(screen.queryByRole("option", { name: /gpt-6\.2-sol/ })).toBeNull();
  await waitFor(() => expect(api.fetchCredentialModels).toHaveBeenCalled());
  await act(async () => pending.resolve({
    freshness: "fresh", total: 1, items: [model("deepseek-v4-pro")],
  }));
  expect(await screen.findByRole("option", { name: /deepseek-v4-pro/ })).toBeVisible();
  expect(screen.queryByRole("option", { name: /gpt-6\.2-sol/ })).toBeNull();
});

it.each(["oauth_subscription", "api_proxy"] as const)("waits for an active %s model list before reporting no matches", async (kind) => {
  offerModels();
  const active = { ...login, kind };
  const row = {
    ...openRouterAgent("codex", [model("vendor/native")], active.credential_id),
    credentialProvider: "openai" as const,
    credentialKinds: [kind],
    satisfyingCredentialSource: kind === "oauth_subscription" ? "byo_oauth" as const : "byo_api_key" as const,
  };
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.fetchAgentModels>>>();
  const proxy = Promise.withResolvers<Awaited<ReturnType<typeof api.fetchCredentialModels>>>();
  const gateway = vi.mocked(api.fetchCredentialModels).getMockImplementation()!;
  vi.mocked(api.fetchCredentialModels).mockImplementation((id, signal, harness) =>
    id === active.credential_id ? proxy.promise : gateway(id, signal, harness));
  stubAgentRoster({ items: [row] }).models.mockReturnValue(pending.promise);
  render(<Picker credentials={[active, key]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  const filter = screen.getByRole("combobox", { name: "Credential filter" });
  expect(filter).toHaveValue(active.credential_id);
  expect(screen.getByRole("option", { name: "initial" })).toBeVisible();
  expect(screen.queryByRole("option", { name: "deepseek-v4-pro" })).toBeNull();

  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "Personal" } });
  expect(screen.getByText("Loading models…")).toBeVisible();
  await act(async () => {
    if (kind === "api_proxy") proxy.resolve({ freshness: "fresh", total: 1, items: [model("vendor/native")] });
    else pending.resolve(row);
  });
  expect(await screen.findByRole("option", { name: /vendor\/native/ })).toBeVisible();
  expect(screen.queryByText("Loading models…")).toBeNull();
});

it("waits for pending keys in the search scope before reporting no matches", async () => {
  const offered = offerModels();
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.fetchCredentialModels>>>();
  vi.mocked(api.fetchCredentialModels).mockImplementation(() => pending.promise);
  render(<Picker credentials={offered.credentials} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  await screen.findByRole("option", { name: /gpt-6\.2-sol/ });
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "deepseek" } });
  expect(screen.queryByText("No models match.")).toBeNull();
  await waitFor(() => expect(api.fetchCredentialModels).toHaveBeenCalled());
  await act(async () => pending.resolve({
    freshness: "fresh", total: 1, items: [{ ...model("deepseek-v4-pro"), displayName: "deepseek-v4-pro" }],
  }));
  expect(await screen.findByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
});

it("falls back instead of waiting when the active key read is paused offline", async () => {
  const offered = offerModels();
  vi.mocked(api.fetchCredentialModels).mockImplementation(() => new Promise(() => {}));
  const { Wrapper } = liveWrapper();
  const props = { userId: "alice", cli: "codex", credentials: offered.credentials,
    models: [{ value: "initial", efforts: ["high"] }], model: "initial", effort: "high",
    onModel: vi.fn(), onEffort: vi.fn() };
  const combobox = (active: string) => (
    <LoopModelCombobox {...props} active={active}>{(model, effort) => <>{model}{effort}</>}</LoopModelCombobox>
  );
  const { rerender } = render(combobox(login.credential_id), { wrapper: Wrapper });
  await screen.findByText(/Personal.*OpenAI/);
  onlineManager.setOnline(false);
  rerender(combobox(key.credential_id));
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  expect(await screen.findByRole("option", { name: /gpt-6\.2-sol/ })).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Credential filter" })).toHaveValue("all");
});

it("keeps a failed key out of search without losing the native sign-in or the saved model", async () => {
  const { credentials } = offerModels();
  vi.mocked(api.fetchCredentialModels).mockRejectedValue(new Error("Unavailable"));
  render(<Picker credentials={credentials} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  expect(await screen.findByText(/could not be loaded/)).toBeVisible();
  expect(await screen.findByRole("option", { name: /gpt-6.2-sol/ })).toBeVisible();
  expect(screen.queryByRole("group", { name: /Lab/ })).toBeNull();
  expect(screen.getByRole("option", { name: "initial" })).toHaveAttribute("aria-selected", "true");
});
