import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { ApiRequestError } from "@/data/client";
import type { PluginSources } from "@/data/plugin-settings-client";
import * as sourcesApi from "@/data/plugin-sources-client";
import { createQueryClient } from "@/lib/query-client";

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

/** The section under a query client, a fresh one unless given, as Settings mounts it. */
function renderSection(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  render(
    <QueryClientProvider client={client}>
      <PluginSourcesSection plugin="alert-triage" spec={SPEC} />
    </QueryClientProvider>,
  );
}

// Review finding (inline `it`, `act` and `waitFor` callbacks carry no docstring), shown invalid: each is an
// argument read in place, as in every other test in this file and `zero-connection.test.tsx`, and its title
// or call says what it does; the named helper `renderSection` has one (Code rule 1).
it("closes the editor and drops found senders once a re-read of the list is refused with 403", async () => {
  vi.spyOn(sourcesApi, "fetchSources")
    .mockResolvedValueOnce({ rows: [{ values: { address: "hello@aikido.dev" }, checks: [] }], needs_sign_in: false, sign_in: false })
    .mockRejectedValueOnce(new ApiRequestError("forbidden", 403));
  vi.spyOn(sourcesApi, "fetchSourceSuggestions").mockResolvedValue([
    { values: { address: "sc-noreply@google.com" }, detail: "New reasons prevent pages from being indexed" },
  ]);
  const client = createQueryClient();
  renderSection(client);
  const user = userEvent.setup();
  await screen.findByText("hello@aikido.dev");
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByRole("button", { name: "Find senders" }));
  await screen.findByRole("list", { name: "Suggested senders" });

  await act(() => client.refetchQueries({ queryKey: ["settings", "plugins", "alert-triage", "sources"], exact: true }));

  await screen.findByText(/Could not read the sources/);
  expect(screen.queryByRole("form", { name: "Edit source" }), "RED-WITNESS a refused list closes the editor").toBeNull();
  expect(screen.queryByRole("list", { name: "Suggested senders" }), "RED-WITNESS a refused list drops found senders").toBeNull();
});

it("keeps found senders gone when a read after the 403 fails another way", async () => {
  vi.spyOn(sourcesApi, "fetchSources")
    .mockResolvedValueOnce({ rows: [{ values: { address: "hello@aikido.dev" }, checks: [] }], needs_sign_in: false, sign_in: false })
    .mockRejectedValueOnce(new ApiRequestError("forbidden", 403))
    .mockRejectedValue(new ApiRequestError("bad gateway", 502));
  vi.spyOn(sourcesApi, "fetchSourceSuggestions").mockResolvedValue([
    { values: { address: "sc-noreply@google.com" }, detail: "New reasons prevent pages from being indexed" },
  ]);
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
  renderSection(client);
  const user = userEvent.setup();
  await screen.findByText("hello@aikido.dev");
  await user.click(screen.getByRole("button", { name: "Find senders" }));
  await screen.findByRole("list", { name: "Suggested senders" });
  const listKey = ["settings", "plugins", "alert-triage", "sources"];

  await act(() => client.refetchQueries({ queryKey: listKey, exact: true }));
  await act(() => client.refetchQueries({ queryKey: listKey, exact: true }));

  await screen.findByText(/Could not read the sources: bad gateway/);
  expect(screen.queryByRole("list", { name: "Suggested senders" }), "RED-WITNESS a later 502 brings back no refused senders").toBeNull();
});

it("closes the editor and drops the list once finding senders again is refused with 403", async () => {
  vi.spyOn(sourcesApi, "fetchSources")
    .mockResolvedValueOnce({ rows: [{ values: { address: "hello@aikido.dev" }, checks: [] }], needs_sign_in: false, sign_in: false })
    .mockRejectedValue(new ApiRequestError("forbidden", 403));
  vi.spyOn(sourcesApi, "fetchSourceSuggestions")
    .mockResolvedValueOnce([{ values: { address: "sc-noreply@google.com" }, detail: "New reasons prevent pages from being indexed" }])
    .mockRejectedValue(new ApiRequestError("forbidden", 403));
  renderSection(createQueryClient());
  const user = userEvent.setup();
  await screen.findByText("hello@aikido.dev");
  await user.click(screen.getByRole("button", { name: "Find senders" }));
  const offered = await screen.findByRole("list", { name: "Suggested senders" });
  await user.click(within(offered).getByRole("button", { name: "Add" }));
  expect(screen.getByRole("form", { name: "New source" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Find senders" }));

  await waitFor(() => expect(screen.queryByRole("form", { name: "New source" }), "RED-WITNESS a refused find closes the editor").toBeNull());
  await waitFor(() => expect(screen.queryByText("hello@aikido.dev"), "RED-WITNESS a refused find drops the saved list").toBeNull());
});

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

it("stops suggesting a sender once it is saved, so it cannot be added twice", async () => {
  const saved = { values: { address: "sc-noreply@google.com" }, checks: [] };
  vi.spyOn(sourcesApi, "fetchSources").mockResolvedValue({ rows: [], needs_sign_in: false, sign_in: false });
  vi.spyOn(sourcesApi, "fetchSourceSuggestions").mockResolvedValue([
    { values: { address: "sc-noreply@google.com" }, detail: "New reasons prevent pages from being indexed" },
  ]);
  vi.spyOn(sourcesApi, "saveSources").mockResolvedValue({ rows: [saved], needs_sign_in: false, sign_in: false });
  renderSection();
  const user = userEvent.setup();

  await user.click(await screen.findByRole("button", { name: "Find senders" }));
  const offered = await screen.findByRole("list", { name: "Suggested senders" });
  await user.click(within(offered).getByRole("button", { name: "Add" }));
  await user.click(screen.getByRole("button", { name: "Save source" }));

  await waitFor(() => expect(screen.queryByRole("list", { name: "Suggested senders" })).toBeNull());
});

it("offers no new draft while a save is in flight, so its success cannot discard one", async () => {
  vi.spyOn(sourcesApi, "fetchSources").mockResolvedValue({
    rows: [{ values: { address: "hello@aikido.dev" }, checks: [] }],
    needs_sign_in: false,
    sign_in: false,
  });
  vi.spyOn(sourcesApi, "saveSources").mockReturnValue(new Promise(() => {}));
  renderSection();
  const user = userEvent.setup();

  await user.click(await screen.findByRole("button", { name: "Add a source" }));
  await user.type(screen.getByRole("textbox"), "sc-noreply@google.com");
  await user.click(screen.getByRole("button", { name: "Save source" }));

  await waitFor(() => expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled());
  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
});
