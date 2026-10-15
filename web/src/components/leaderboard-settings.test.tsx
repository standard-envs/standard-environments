import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { LeaderboardSettingsPanel } from "./leaderboard-settings";

const ID = "00000000-0000-4000-8000-000000000001";
const SECOND = "00000000-0000-4000-8000-000000000002";
const settings = { version: "original", archived: false, task_ids: null, tasks: [
  { task_id: ID, task_name: "Alpha", task_digest: "sha256:abc" },
  { task_id: SECOND, task_name: "Beta", task_digest: "sha256:def" },
] };

/** Render the editor with inspectable requests and save/cancel callbacks. */
function mount(data: object = settings, refuse = false) {
  const fetch = vi.fn(/** Serve settings or a simulated concurrency refusal. */ async (_url: string, init?: RequestInit) => new Response(JSON.stringify(
    init?.method === "PUT" && refuse ? { detail: "settings changed; reload" } : data,
  ), { status: init?.method === "PUT" && refuse ? 409 : 200 }));
  vi.stubGlobal("fetch", fetch);
  const saved = vi.fn(/** Record successful save completion. */ async () => {});
  const close = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const content = <QueryClientProvider client={client}><LeaderboardSettingsPanel benchmarkId={ID} devUserId="owner" onSaved={saved} onClose={close} /></QueryClientProvider>;
  const view = render(content);
  return { fetch, saved, close, client, view, content };
}

afterEach(/** Release DOM fixtures and fetch overrides. */ () => { cleanup(); vi.unstubAllGlobals(); });

/** Verify the editor saves only the selected tasks and concurrency token. */
it("saves only the selected tasks and concurrency token", async () => {
  const { fetch, saved } = mount();
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.click(screen.getByLabelText(/Beta/));
  expect(screen.getByText(/1 of 2 tasks included/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for the save callback. */ () => expect(saved).toHaveBeenCalledOnce());
  expect(JSON.parse(String(fetch.mock.calls.find(/** Locate the submitted save. */ ([, init]) => init?.method === "PUT")?.[1]?.body))).toEqual({ version: "original", task_ids: [ID], source_group_id: null, ignore_task_versions: false, source_version: null });
});

/** Verify the editor restores all-current mode with null rather than a frozen list. */
it("restores all-current mode with null rather than a frozen list", async () => {
  const { fetch, saved } = mount({ ...settings, task_ids: [ID] });
  fireEvent.click(await screen.findByLabelText("All current tasks"));
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for the save callback. */ () => expect(saved).toHaveBeenCalledOnce());
  expect(JSON.parse(String(fetch.mock.calls.find(/** Locate the submitted save. */ ([, init]) => init?.method === "PUT")?.[1]?.body)).task_ids).toBeNull();
});

/** Verify the editor does not save on cancel and rejects an empty explicit selection. */
it("does not save on cancel and rejects an empty explicit selection", async () => {
  const { fetch, close } = mount();
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
  expect(screen.getByRole("button", { name: "Save and recalculate" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(close).toHaveBeenCalledOnce();
  expect(fetch.mock.calls.some(/** Detect any save request. */ ([, init]) => init?.method === "PUT")).toBe(false);
});

/** Verify the editor preserves unsaved selections when a save is refused. */
it("preserves unsaved selections when a save is refused", async () => {
  const { saved } = mount(settings, true);
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.click(screen.getByLabelText(/Beta/));
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("settings changed; reload");
  expect(screen.getByLabelText(/Alpha/)).toBeChecked();
  expect(screen.getByLabelText(/Beta/)).not.toBeChecked();
  expect(saved).not.toHaveBeenCalled();
});

/** Verify the editor filters the task checklist without dropping hidden selections. */
it("filters the task checklist without dropping hidden selections", async () => {
  const { fetch, saved } = mount();
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.change(screen.getByLabelText("Find leaderboard tasks"), { target: { value: "Alpha" } });
  expect(screen.queryByLabelText(/Beta/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for the save callback. */ () => expect(saved).toHaveBeenCalledOnce());
  expect(JSON.parse(String(fetch.mock.calls.find(/** Locate the submitted save. */ ([, init]) => init?.method === "PUT")?.[1]?.body)).task_ids).toEqual([ID, SECOND]);
});

/** Verify the editor keeps the opened token and edits when settings refetch in the background. */
it("keeps the opened token and edits when settings refetch in the background", async () => {
  const data = { ...settings };
  const { fetch, saved, client } = mount(data);
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.click(screen.getByLabelText(/Beta/));
  data.version = "newer";
  await client.invalidateQueries();
  expect(screen.getByLabelText(/Beta/)).not.toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for the save callback. */ () => expect(saved).toHaveBeenCalledOnce());
  expect(JSON.parse(String(fetch.mock.calls.find(/** Locate the submitted save. */ ([, init]) => init?.method === "PUT")?.[1]?.body))).toEqual({ version: "original", task_ids: [ID], source_group_id: null, ignore_task_versions: false, source_version: null });
});


/** Verify the editor waits for fresh settings on reopen instead of freezing cached selection. */
it("waits for fresh settings on reopen instead of freezing cached selection", async () => {
  const data = { ...settings, task_ids: null as string[] | null };
  const { view, content } = mount(data);
  expect(await screen.findByLabelText("All current tasks")).toBeChecked();
  view.rerender(<></>);
  data.task_ids = [ID];
  data.version = "saved-selection";
  view.rerender(content);
  await waitFor(/** Wait for fresh saved choices on reopen. */ () => expect(screen.getByLabelText("Selected tasks")).toBeChecked());
  expect(screen.getByLabelText(/Alpha/)).toBeChecked();
  expect(screen.getByLabelText(/Beta/)).not.toBeChecked();
});

/** Prevent edits and save requests for archived benchmarks. */
it("renders archived settings read-only", async () => {
  const { fetch } = mount({ ...settings, archived: true });
  expect(await screen.findByText("This benchmark is archived; settings are read-only.")).toBeInTheDocument();
  expect(screen.getByLabelText("Selected tasks")).toBeDisabled();
  const save = screen.getByRole("button", { name: "Save and recalculate" });
  expect(save).toBeDisabled();
  fireEvent.click(save);
  expect(fetch.mock.calls.some(/** Detect any save request. */ ([, init]) => init?.method === "PUT")).toBe(false);
});

/** Preserve the edit snapshot when a background settings read fails. */
it("keeps edits and the original token after a failed settings refetch", async () => {
  const { fetch, saved, client } = mount();
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.click(screen.getByLabelText(/Beta/));
  fireEvent.change(screen.getByLabelText("Find leaderboard tasks"), { target: { value: "Alpha" } });
  const input = screen.getByLabelText("Find leaderboard tasks");
  fetch.mockRejectedValueOnce(new Error("settings offline"));
  await act(/** Flush the failed read and TanStack notification batch. */ async () => {
    await client.invalidateQueries();
    await new Promise(/** Wait for scheduled query notifications. */ (resolve) => setTimeout(resolve, 0));
  });
  expect(screen.getByLabelText("Find leaderboard tasks")).toBe(input);
  expect(input).toHaveValue("Alpha");
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for the save callback. */ () => expect(saved).toHaveBeenCalledOnce());
  expect(JSON.parse(String(fetch.mock.calls.find(/** Locate the submitted save. */ ([, init]) => init?.method === "PUT")?.[1]?.body))).toEqual({ version: "original", task_ids: [ID], source_group_id: null, ignore_task_versions: false, source_version: null });
});

/** Select historical group tasks and opt into version-independent matching. */
it("selects run-group tasks and any-version matching", async () => {
  const groupId = "00000000-0000-4000-8000-000000000003";
  const { fetch, saved } = mount({ ...settings, run_groups: [{ group_id: groupId, created_at: "2026-10-15T12:00:00Z", version: "source-token", tasks: [settings.tasks[1]] }] });
  fireEvent.change(await screen.findByLabelText("Leaderboard task source"), { target: { value: groupId } });
  expect(await screen.findByText(/1 of 1 tasks included/)).toBeInTheDocument();
  expect(fetch.mock.calls.some(/** Find the requested group read. */ ([url]) => url.includes(`source_group_id=${groupId}`))).toBe(true);
  fireEvent.click(screen.getByLabelText("Selected tasks"));
  expect(screen.getByLabelText(/Beta/)).toBeChecked();
  expect(screen.queryByLabelText(/Alpha/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Task version matching"), { target: { value: "any" } });
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body).toEqual({ version: "original", task_ids: [SECOND], source_group_id: groupId, ignore_task_versions: true, source_version: "source-token" });
});

/** Saved source and mode survive opening; switching back restores current task choices. */
it("opens saved group settings and switches back to current tasks", async () => {
  const groupId = "00000000-0000-4000-8000-000000000003";
  const { fetch, saved } = mount({ ...settings, source_group_id: groupId, ignore_task_versions: true,
    run_groups: [{ group_id: groupId, created_at: "2026-10-15T12:00:00Z", task_count: 1, version: "group-version", tasks: [settings.tasks[1]] }] });
  expect(await screen.findByLabelText("Task version matching")).toHaveValue("any");
  expect(screen.getByLabelText("Leaderboard task source")).toHaveValue(groupId);
  fireEvent.change(screen.getByLabelText("Leaderboard task source"), { target: { value: "" } });
  expect(await screen.findByText(/2 of 2 tasks included/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for saved settings. */ () => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(/** Find the PUT. */ ([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body).toEqual({ version: "original", task_ids: null, source_group_id: null, ignore_task_versions: true, source_version: null });
});

/** A failed source read cannot discard the current unsaved task selection. */
it("retains edits when loading another source fails", async () => {
  const groupId = "00000000-0000-4000-8000-000000000003";
  const { fetch } = mount({ ...settings, run_groups: [{ group_id: groupId, created_at: "2026-10-15T12:00:00Z", task_count: 1, tasks: [] }] });
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.click(screen.getByLabelText(/Beta/));
  fetch.mockImplementationOnce(/** Refuse only the requested source read. */ async () => new Response(JSON.stringify({ detail: "source unavailable" }), {status:503}));
  fireEvent.change(screen.getByLabelText("Leaderboard task source"), { target: { value: groupId } });
  expect(await screen.findByRole("alert")).toHaveTextContent("source unavailable");
  expect(screen.getByLabelText("Leaderboard task source")).toHaveValue("");
  expect(screen.getByLabelText(/Alpha/)).toBeChecked();
  expect(screen.getByLabelText(/Beta/)).not.toBeChecked();
});

/** Allow restoring automatic membership after every current task has been removed. */
it("saves all-current mode with no current tasks but rejects an explicit empty selection", async () => {
  const { fetch, saved } = mount({ ...settings, tasks: [], task_ids: [ID] });
  expect(await screen.findByLabelText("Selected tasks")).toBeChecked();
  expect(screen.getByRole("button", { name: "Save and recalculate" })).toBeDisabled();
  fireEvent.click(screen.getByLabelText("All current tasks"));
  expect(screen.getByRole("button", { name: "Save and recalculate" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for the reset to save. */ () => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(/** Find the reset request. */ ([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body).toEqual({ version: "original", task_ids: null, source_group_id: null, ignore_task_versions: false, source_version: null });
});
