import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Credential } from "@/contracts";
import type { PluginSettings } from "@/data/plugin-settings-client";

import { WorkflowProxyLine } from "./workflow-proxy-line";
import { AGY_ID, WORKFLOW_PLUGIN_HREF as HREF, workflowCredential as credential, workflowPluginCard as card } from "./workflow-proxy-line.test-support";

const USER = "user-1";
const PROXY_ID = "c0000000-0000-4000-8000-000000000002";
const KEY_ID = "c0000000-0000-4000-8000-000000000003";
const GONE_ID = "c0000000-0000-4000-8000-000000000004";

const mocks = vi.hoisted(() => ({
  usePluginCards: vi.fn(),
  useVault: vi.fn(),
  useRemovedCredential: vi.fn(),
}));

vi.mock("@/lib/identity", () => ({
  useIdentity: /** The signed-in viewer. */ () => ({ identity: { userId: USER, role: "contributor" } }),
}));
vi.mock("@/data/plugin-cards-hooks", () => ({
  usePluginCards: mocks.usePluginCards,
}));
vi.mock("@/data/hooks", () => ({
  useVault: mocks.useVault,
  useRemovedCredential: mocks.useRemovedCredential,
}));

/** Supply the card and credential hook answers for this render. */
function stubState({
  cards,
  credentials,
  removed,
  pluginsPending = false,
  pluginsError = false,
  vaultError = null,
}: {
  cards?: readonly PluginSettings[];
  credentials?: readonly Credential[];
  removed?: Credential;
  pluginsPending?: boolean;
  pluginsError?: boolean;
  vaultError?: Error | null;
}) {
  mocks.usePluginCards.mockReturnValue({
    data: cards,
    isPending: pluginsPending,
    isLoading: pluginsPending,
    isError: pluginsError,
    error: pluginsError ? new Error("plugins boom") : null,
  });
  mocks.useVault.mockReturnValue({
    isLoading: credentials === undefined && vaultError === null,
    error: vaultError,
    resources: { credentials },
  });
  mocks.useRemovedCredential.mockReturnValue(removed);
}

beforeEach(() => {
  mocks.usePluginCards.mockReset();
  mocks.useVault.mockReset();
  mocks.useRemovedCredential.mockReset();
});

afterEach(() => {
  cleanup();
});

it("shows an agy pick's name and kind with the compact Change link", () => {
  const other = {
    ...card(null), plugin: "skill-refinement", title: "Skill refinement", external: false, ownPicks: false, roles: [],
    agent: "claude-code", model: "claude-sonnet-4-5", pickedModel: "claude-sonnet-4-5", credentialId: KEY_ID,
  };
  stubState({ cards: [other, card(AGY_ID)], credentials: [credential()] });

  render(<WorkflowProxyLine />);

  expect(screen.getByText("Plugins pick:")).toBeVisible();
  expect(screen.getByText("antigravity-cli · gemini-3-pro")).toBeVisible();
  expect(screen.getByText("my-agy-login (OAuth subscription)")).toBeVisible();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("switch")).toBeNull();
  expect(document.body).not.toHaveTextContent("token");
  expect(document.body).not.toHaveTextContent(AGY_ID);
  expect(mocks.useVault).toHaveBeenCalledWith(USER);
  const link = screen.getByRole("link", { name: "Change Workflow refinement plugin pick in Settings" });
  expect(link).toHaveAttribute("href", HREF);
  expect(link).toHaveTextContent("Change");
  expect(mocks.useRemovedCredential).toHaveBeenCalledWith(USER, AGY_ID, [credential()]);
});

it("shows a removed credential using the Plugins page's own wording", () => {
  const gone = credential({ id: GONE_ID, label: "old-agy-login", usable: false, revokedAt: "2026-12-25T12:00:00Z" });
  stubState({ cards: [card(GONE_ID)], credentials: [], removed: gone });

  render(<WorkflowProxyLine />);

  expect(screen.getByText("old-agy-login — removed")).toBeVisible();
  expect(screen.getByRole("link", { name: "Change Workflow refinement plugin pick in Settings" })).toHaveAttribute("href", HREF);
});

it("renders nothing and reads neither plugins nor credentials for a non-owner", () => {
  stubState({ cards: [card(AGY_ID)], credentials: [credential()] });

  const { container } = render(<WorkflowProxyLine owned={false} />);

  expect(container).toBeEmptyDOMElement();
  expect(mocks.usePluginCards).not.toHaveBeenCalled();
  expect(mocks.useVault).not.toHaveBeenCalled();
  expect(mocks.useRemovedCredential).not.toHaveBeenCalled();
});

it("shows CLI API proxy and API key kinds for non-agy picks", () => {
  stubState({
    cards: [card(PROXY_ID, "everyone", "codex", "gpt-5")],
    credentials: [credential({ id: PROXY_ID, provider: "openai", kind: "api_proxy", credentialSource: "byo_api_key", label: "team-proxy" })],
  });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByText("codex · gpt-5")).toBeVisible();
  expect(screen.getByText("team-proxy (CLI API proxy)")).toBeVisible();
  first.unmount();

  stubState({
    cards: [card(KEY_ID, "everyone", "claude-code", "claude-sonnet-4-5")],
    credentials: [credential({ id: KEY_ID, provider: "anthropic", kind: "api_key", credentialSource: "byo_api_key", label: "anthropic-key" })],
  });
  render(<WorkflowProxyLine />);
  expect(screen.getByText("claude-code · claude-sonnet-4-5")).toBeVisible();
  expect(screen.getByText("anthropic-key (API key)")).toBeVisible();
});

it("marks an unusable live credential and a missing credential", () => {
  stubState({
    cards: [card(AGY_ID)],
    credentials: [credential({ usable: false, health: "expired" })],
  });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByText("my-agy-login (OAuth subscription) · Unavailable")).toBeVisible();
  first.unmount();

  stubState({ cards: [card(GONE_ID)], credentials: [], removed: undefined });
  render(<WorkflowProxyLine />);
  expect(screen.getByText("Credential unavailable")).toBeVisible();
});

it("shows Uses your defaults when nothing is picked and Off when switched off", () => {
  stubState({ cards: [card(null)], credentials: [] });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByText("Uses your defaults")).toBeVisible();
  expect(mocks.useVault).not.toHaveBeenCalled();
  first.unmount();

  stubState({ cards: [card(AGY_ID, "off")], credentials: [credential()] });
  render(<WorkflowProxyLine />);
  expect(screen.getByText("Off")).toBeVisible();
  expect(mocks.useVault).not.toHaveBeenCalled();
  expect(mocks.useRemovedCredential).not.toHaveBeenCalled();
});

it("renders nothing when the workflow-refinement card is absent", () => {
  stubState({ cards: [], credentials: [] });

  const { container } = render(<WorkflowProxyLine />);

  expect(container).toBeEmptyDOMElement();
  expect(mocks.useVault).not.toHaveBeenCalled();
});

it("shows loading while plugins or credentials are still pending", () => {
  stubState({ cards: undefined, credentials: [], pluginsPending: true });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByRole("status")).toHaveTextContent("Plugins pick: loading…");
  first.unmount();

  stubState({ cards: [card(AGY_ID)], credentials: undefined });
  render(<WorkflowProxyLine />);
  expect(screen.getByRole("status")).toHaveTextContent("loading…");
});

it("shows errors from plugins and from credentials", () => {
  stubState({ cards: undefined, credentials: [], pluginsError: true });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByRole("alert")).toHaveTextContent("Could not read the plugins.");
  first.unmount();

  stubState({ cards: [card(AGY_ID)], credentials: undefined, vaultError: new Error("boom") });
  render(<WorkflowProxyLine />);
  expect(screen.getByRole("alert")).toHaveTextContent("Could not load credentials.");
});

it("includes the saved harness and model ahead of the credential summary", () => {
  stubState({
    cards: [card(PROXY_ID, "everyone", "claude-code", "claude-opus-5-5")],
    credentials: [credential({ id: PROXY_ID, provider: "anthropic", kind: "api_proxy", credentialSource: "byo_api_key", label: "anthropic" })],
  });
  render(<WorkflowProxyLine />);

  expect(screen.getByText("claude-code · claude-opus-5-5")).toBeVisible();
  expect(screen.getByText("anthropic (CLI API proxy)")).toBeVisible();
});

it("omits the agent/model prefix when the pick names only a credential", () => {
  const credOnly = card(AGY_ID);
  const role = { ...credOnly.roles![0]!, agent: null, model: null, pickedModel: null };
  stubState({ cards: [{ ...credOnly, roles: [role] }], credentials: [credential()] });
  render(<WorkflowProxyLine />);

  expect(screen.getByText("my-agy-login (OAuth subscription)")).toBeVisible();
  expect(screen.queryByText("antigravity-cli · gemini-3-pro")).toBeNull();
});
