import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { PluginSources } from "@/data/plugin-settings-client";
import * as sourcesApi from "@/data/plugin-sources-client";

import { PluginSourcesSection } from "./plugin-sources";

afterEach(() => {
  vi.restoreAllMocks();
});

/** The alert-triage manifest's table, trimmed to the field that names a source. */
const SPEC: PluginSources = {
  title: "Mail sources",
  key: "address",
  fields: [{ name: "address", label: "Sender address", kind: "text", required: true, help: "" }],
};

/** The section under a fresh query client, as Settings mounts it. */
function renderSection() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <PluginSourcesSection plugin="alert-triage" spec={SPEC} />
    </QueryClientProvider>,
  );
}

it("offers no change until the saved list has loaded, so a failed read cannot replace it", async () => {
  vi.spyOn(sourcesApi, "fetchSources").mockRejectedValue(new Error("Gmail did not answer"));
  const save = vi.spyOn(sourcesApi, "saveSources");
  renderSection();

  await screen.findByText(/Could not read the sources/);
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  expect(save).not.toHaveBeenCalled();
});

it("offers Add once the list has loaded", async () => {
  vi.spyOn(sourcesApi, "fetchSources").mockResolvedValue({
    rows: [{ values: { address: "hello@aikido.dev" }, checks: [] }],
    needs_sign_in: false,
    sign_in: false,
  });
  renderSection();

  await screen.findByText("hello@aikido.dev");
  await waitFor(() => expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled());
});
