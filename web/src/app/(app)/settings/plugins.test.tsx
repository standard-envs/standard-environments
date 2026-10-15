import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Credential } from "@/contracts";
import * as api from "@/data/client";
import * as pluginsApi from "@/data/plugin-settings-client";
import * as download from "@/lib/download";

import { Plugins } from "./plugins";

afterEach(() => vi.restoreAllMocks());
beforeEach(() => void vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue([]));

const CREDENTIAL_ID = "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c";

/** The shipped run-analysis plugin with nothing saved yet. */
const UNSET: pluginsApi.PluginSettings = {
  plugin: "run-analysis",
  title: "Run analysis",
  version: "0.3.0",
  description: "Explain why tasks passed or failed.",
  launch: "everyone",
  agent: null,
  model: null,
  credentialId: null,
  agentOptions: {},
  pickedModel: null,
  clis: ["codex"],
  updatedAt: null,
};

it("saves who may launch a plugin, and an unpicked plugin as waiting", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([
    { id: CREDENTIAL_ID, label: "Analysis key", hint: "sk-ant-…4f2a", usable: true } as Credential,
  ]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(UNSET);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("Launches wait until a CLI, model and credential are picked.")).toBeInTheDocument();
  expect(screen.getByText("Supported harnesses: codex.")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Manage private skill revisions" })).toHaveAttribute("href", "/settings?section=skill-revisions");
  expect(screen.getByText(/run's agent holds the credential while it reads the run's files/)).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "how its runs are made" })).toBeInTheDocument();
  await user.selectOptions(screen.getByLabelText("who can launch it"), "admins");
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("run-analysis", {
    launch: "admins",
    agent: null,
    model: null,
    credentialId: null,
    agentOptions: {},
    pickedModel: null,
  });
  expect(await screen.findByRole("status")).toHaveTextContent("Saved.");
});

it.each([
  { conversational: true, launch: "everyone", expected: "admins" },
  { conversational: true, launch: "off", expected: "off" },
  { conversational: false, launch: "everyone", expected: "everyone" },
  { conversational: false, launch: "off", expected: "off" },
] as const)("saves the displayed launch policy for conversational=$conversational with saved $launch", async ({ conversational, launch, expected }) => {
  const user = userEvent.setup();
  const settings: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: conversational ? "task-qa" : "run-analysis",
    conversational,
    launch,
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([settings]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue({ ...settings, launch: expected });
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByLabelText("who can launch it")).toHaveValue(expected);
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(save).toHaveBeenCalledWith(settings.plugin, expect.objectContaining({ launch: expected }));
  expect(await screen.findByRole("status")).toHaveTextContent("Saved.");
});

it("saves Off even when the saved pick is no longer runnable", async () => {
  const user = userEvent.setup();
  const broken: pluginsApi.PluginSettings = {
    ...UNSET,
    agent: "codex",
    model: "openai/gpt-6-luna",
    pickedModel: "gpt-6-luna",
    credentialId: CREDENTIAL_ID,
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([broken]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(UNSET);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const button = await screen.findByRole("button", { name: "Save" });
  expect(button).toBeDisabled();
  await user.selectOptions(screen.getByLabelText("who can launch it"), "off");
  await user.click(button);

  expect(save).toHaveBeenCalledWith("run-analysis", expect.objectContaining({ launch: "off" }));
});

/** An admin opens a run under recent runs and saves one of its kept files. */
it("lists a plugin's recent runs and downloads a kept trace", async () => {
  const user = userEvent.setup();
  const analysisId = "7718d80d-9351-4edb-b264-0d892d36518c";
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue([
    {
      analysisId,
      targetKind: "run_group",
      status: "ready",
      producer: "run-analysis@0.3.0",
      model: "openai/gpt-6.1-sol",
      error: null,
      createdAt: "2026-10-12T16:09:30Z",
    },
  ]);
  const files = vi
    .spyOn(pluginsApi, "fetchPluginRunFiles")
    .mockResolvedValue(["result.json", "traces/home/.codex/sessions/rollout-a.jsonl.trajectory.json"]);
  const blob = new Blob(["{}"]);
  const fetchFile = vi.spyOn(pluginsApi, "fetchPluginRunFile").mockResolvedValue({ filename: "x.json", blob });
  const saved = vi.spyOn(download, "saveBlob").mockImplementation(() => {});
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: /run group.*gpt-6\.1-sol.*ready/ }));
  await user.click(await screen.findByRole("button", { name: "traces/home/.codex/sessions/rollout-a.jsonl.trajectory.json" }));

  expect(files).toHaveBeenCalledWith(analysisId, expect.anything());
  expect(fetchFile).toHaveBeenCalledWith(analysisId, "traces/home/.codex/sessions/rollout-a.jsonl.trajectory.json");
  expect(saved).toHaveBeenCalledWith("x.json", blob);
  expect(screen.getByRole("link", { name: "open the report" })).toHaveAttribute("href", `/benchmarks/analyses/${analysisId}`);

  const zip = new Blob(["PK"]);
  const fetchAll = vi.spyOn(pluginsApi, "fetchPluginRunArchive").mockResolvedValue({ filename: "run.zip", blob: zip });
  await user.click(screen.getByRole("button", { name: "download all (.zip)" }));

  expect(fetchAll).toHaveBeenCalledWith(analysisId);
  expect(saved).toHaveBeenCalledWith("run.zip", zip);
});
