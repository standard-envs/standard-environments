import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { Credential } from "@/contracts";
import * as api from "@/data/client";
import * as pluginsApi from "@/data/plugin-settings-client";

import { Plugins } from "./plugins";

afterEach(() => vi.restoreAllMocks());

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
  exact: false,
  credentialId: null,
  gateway: null,
  agentOptions: {},
  harnessVersion: null,
  compaction: null,
  pickedModel: null,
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

  expect(await screen.findByText("Launches wait until a harness and model are picked.")).toBeInTheDocument();
  expect(screen.getByText(/run's agent holds the credential while it reads the run's files/)).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "how its runs are made" })).toBeInTheDocument();
  await user.selectOptions(screen.getByLabelText("who can launch it"), "admins");
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("run-analysis", {
    launch: "admins",
    agent: null,
    model: null,
    exact: false,
    credentialId: null,
    gateway: null,
    agentOptions: {},
    harnessVersion: null,
    compaction: null,
    pickedModel: null,
  });
  expect(await screen.findByRole("status")).toHaveTextContent("Saved.");
});
