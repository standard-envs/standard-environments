import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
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

it("keeps the active sign-in first and selects the filtered key by keyboard without repeating its model id", async () => {
  render(<Picker credentials={offerModels().credentials} />, { wrapper: liveWrapper().Wrapper });
  const button = screen.getByRole("button", { name: "Model: initial" });
  fireEvent.keyDown(button, { key: "ArrowDown" });
  const result = await screen.findByRole("option", { name: "deepseek-v4-pro" });
  expect(result).toHaveTextContent(/^deepseek-v4-pro$/);
  expect(screen.getAllByRole("group")[0]).toHaveAccessibleName(/Personal.*active/);
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "DEEP" } });
  expect(screen.getAllByRole("option").filter((row) => row.closest('[role="listbox"]'))).toEqual([result]);
  fireEvent.keyDown(search, { key: "Enter" });
  expect(button).toHaveFocus();
  expect(button).toHaveTextContent("deepseek-v4-pro");
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id + " unset");
  expect(screen.getByRole("combobox")).toHaveTextContent("low");
});

it("searches a truncated OpenRouter catalog on demand and keeps the query when showing more", async () => {
  const router = { ...key, provider: "openrouter" };
  const row = openRouterAgent("codex", [model("vendor/first")], key.credential_id);
  stubAgentRoster({ items: [{ ...row, modelCatalog: { ...row.modelCatalog, truncated: true, providerTotal: 3 } }] });
  const search = vi.spyOn(api, "fetchOpenRouterModelSearch").mockImplementation(async ({ q, offset = 0 } = {}) => ({
    items: [{ ...model(`vendor/${q}-${offset}`), displayName: "A friendly name" }],
    offset, limit: 1, total: 2, providerTotal: 3,
  }));
  render(<Picker credentials={[router]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  expect(await screen.findByRole("option", { name: /vendor\/first/ })).toBeVisible();
  expect(search).not.toHaveBeenCalled();
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "needle" } });
  await screen.findByRole("option", { name: "vendor/needle-0 A friendly name" });
  fireEvent.click(screen.getByRole("button", { name: "Show more" }));
  fireEvent.click(await screen.findByRole("option", { name: "vendor/needle-1 A friendly name" }));
  expect(screen.getByRole("button", { name: "Model: vendor/needle-1" })).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id + " high");
  expect(screen.getByRole("option", { name: "minimal" })).toBeVisible();
  expect(screen.getByRole("option", { name: "none" })).toBeVisible();
});

it("keeps effort editable when a saved OpenRouter model is beyond the embedded page", async () => {
  const row = openRouterAgent("codex", [model("vendor/first")], key.credential_id);
  stubAgentRoster({ items: [{ ...row, modelCatalog: { ...row.modelCatalog, truncated: true, providerTotal: 3 } }] });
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
  expect(screen.getByRole("combobox")).toHaveValue("high");
  expect(screen.queryByRole("option", { name: "low" })).toBeVisible();
});

it("shares one OpenRouter search across keys and selects the key from the chosen group", async () => {
  const row = openRouterAgent("codex", [model("vendor/first")]);
  stubAgentRoster({ items: [{ ...row, modelCatalog: { ...row.modelCatalog, truncated: true } }] });
  const search = vi.spyOn(api, "fetchOpenRouterModelSearch").mockResolvedValue({
    items: [model("vendor/shared")], offset: 0, limit: 50, total: 1, providerTotal: 2,
  });
  const routers = [login, key].map((item) => ({ ...item, provider: "openrouter", kind: "api_key" }));
  render(<Picker credentials={routers} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "shared" } });
  const results = await screen.findAllByRole("option", { name: /vendor\/shared/ });
  expect(results).toHaveLength(2);
  fireEvent.click(results[1]);
  expect(screen.getByRole("status")).toHaveTextContent(key.credential_id);
  expect(search).toHaveBeenCalledTimes(1);
});

it("clears and disables effort for an unfolded Antigravity slug", async () => {
  const slug = "gemini-4-neon-xhigh";
  const native = openRouterAgent("antigravity-cli", [model(slug)]);
  stubAgentRoster({ items: [{ ...native, credentialProvider: "antigravity", credentialKinds: ["oauth_subscription"],
    satisfyingCredentialSource: "byo_oauth" }] });
  render(<Picker cli="agy" credentials={[{ ...login, provider: "antigravity" }]} />, { wrapper: liveWrapper().Wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Model: initial" }));
  fireEvent.click(await screen.findByRole("option", { name: /gemini-4-neon-xhigh/ }));
  expect(screen.getByRole("combobox")).toBeDisabled();
  expect(screen.getByRole("combobox")).toHaveDisplayValue("Included in model name");
  expect(screen.getByRole("status")).toHaveTextContent("unset");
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
