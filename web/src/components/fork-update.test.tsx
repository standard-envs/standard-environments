import { MutationObserver, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { BehindFork, ForkUpdatePlan, TaskState } from "@/contracts";
import * as forkApi from "@/data/custom-benchmarks-client";
import { queryKeys } from "@/data/hooks";
import { IdentityProvider } from "@/lib/identity";
import { PRESETS } from "@/lib/identity-store";
import { taskPageHref } from "@/lib/task-links";

import { ForkUpdateButton, ForkUpdateDialog, UpdateAllDialog } from "./fork-update";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const FORK = "f0000000-0000-4000-8000-00000000000f";
const UPDATED = "f0000000-0000-4000-8000-0000000000f3";
const OWNED_FORK = { id: FORK, isFork: true, contributorId: PRESETS.contributor.userId };
const PLAN: ForkUpdatePlan = {
  fromVersion: 1,
  toVersion: 2,
  files: [
    { path: "instruction.md", source: "conflict" },
    { path: "tests/test.sh", source: "origin" },
  ],
};

afterEach(() => {
  push.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** Renders the button in a fresh query client, as the task page and tables mount it. */
function providers({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

it("opens Update fork on a current fork and shows nothing to update without saving", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ code: "fork_up_to_date", detail: "No newer origin version is available." }), {
      status: 409,
    }),
  );
  vi.stubGlobal("fetch", fetchMock);
  render(
    <ForkUpdateButton task={OWNED_FORK} />,
    { wrapper: providers },
  );

  expect(fetchMock).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Update fork" }));
  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  expect(await within(dialog).findByText("This fork is up to date. There’s nothing to update.")).toBeVisible();
  expect(within(dialog).getAllByRole("button")).toEqual([within(dialog).getByRole("button", { name: "Close" })]);
  fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));

  expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
    expect.stringContaining(`/forks/${FORK}/update`),
    expect.objectContaining({ method: "GET" }),
  );
  expect(screen.queryByRole("dialog")).toBeNull();
});

/** Opens the dialog over the fork and returns it once the plan has loaded. */
async function openDialog(): Promise<HTMLElement> {
  render(<ForkUpdateButton task={OWNED_FORK} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Update fork" }));
  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  await within(dialog).findByText("Update from origin v1 to v2");
  return dialog;
}

it("shows the action on a fork but disables it for someone other than the owner", () => {
  const { rerender } = render(
    <ForkUpdateButton task={{ ...OWNED_FORK, contributorId: "someone-else" }} />,
    { wrapper: providers },
  );
  expect(screen.getByRole("button", { name: "Update fork" })).toBeDisabled();
  rerender(<ForkUpdateButton task={{ ...OWNED_FORK, isFork: false }} />);
  expect(screen.queryByRole("button")).toBeNull();
});

it("disables the fork owner's action in a read-only identity", () => {
  render(
    <IdentityProvider initialIdentity={{ ...PRESETS.lab, userId: OWNED_FORK.contributorId }}>
      <ForkUpdateButton task={OWNED_FORK} />
    </IdentityProvider>,
    { wrapper: providers },
  );
  expect(screen.getByRole("button", { name: "Update fork" })).toBeDisabled();
});

it("opens the dialog on the page body, outside the header that would clip it", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const { container } = render(<ForkUpdateButton task={OWNED_FORK} />, {
    wrapper: providers,
  });
  fireEvent.click(screen.getByRole("button", { name: "Update fork" }));

  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  await within(dialog).findByText("Update from origin v1 to v2");
  expect(container.contains(dialog)).toBe(false);
  expect(document.body.contains(dialog)).toBe(true);
});

it("lists each file's source and takes the origin's copy of a conflict by default", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 3, state: "accepted" });

  const dialog = await openDialog();
  expect(within(dialog).getByText("instruction.md")).toBeVisible();
  expect(within(dialog).getByText("both changed")).toBeVisible();
  expect(within(dialog).getByText("origin's change")).toBeVisible();
  expect(within(dialog).queryByRole("status")).toBeNull();

  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  await waitFor(() => expect(push).toHaveBeenCalledWith(taskPageHref(UPDATED)));
  expect(update).toHaveBeenCalledWith(FORK, 2, []);
});

it("sends the conflicts the owner keeps and says the new version is a draft", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 3, state: "accepted" });

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("checkbox", { name: "Keep my copy of instruction.md" }));
  expect(within(dialog).getByRole("status")).toHaveTextContent("draft");
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  await waitFor(() => expect(update).toHaveBeenCalledWith(FORK, 2, ["instruction.md"]));
});

it("names each conflict's keep checkbox by its file path", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue({
    ...PLAN,
    files: [
      { path: "instruction.md", source: "conflict" },
      { path: "tests/test.sh", source: "conflict" },
    ],
  });
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 3, state: "draft" });

  const dialog = await openDialog();
  const instruction = within(dialog).getByRole("checkbox", { name: "Keep my copy of instruction.md" });
  const tests = within(dialog).getByRole("checkbox", { name: "Keep my copy of tests/test.sh" });
  expect(instruction).not.toBeChecked();
  expect(tests).not.toBeChecked();
  fireEvent.click(tests);
  expect(instruction).not.toBeChecked();
  expect(tests).toBeChecked();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  await waitFor(() => expect(update).toHaveBeenCalledWith(FORK, 2, ["tests/test.sh"]));
});

it("says a fork-only edit makes the new version a draft before anything is kept", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue({
    ...PLAN,
    files: [{ path: "solution/solve.sh", source: "fork" }],
  });

  const dialog = await openDialog();
  expect(within(dialog).getByText("your edit, kept")).toBeVisible();
  expect(within(dialog).getByRole("status")).toHaveTextContent("draft");
});

it("shows the server's refusal and stays on the fork", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  vi.spyOn(forkApi, "updateFork").mockRejectedValue(
    new Error("your draft of this fork has unsaved edits: save or discard your draft first"),
  );

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  expect(await within(dialog).findByRole("alert")).toHaveTextContent(
    "Update failed: your draft of this fork has unsaved edits",
  );
  expect(push).not.toHaveBeenCalled();
});

it("rereads the benchmark rows after a refusal, as a saved update does", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  vi.spyOn(forkApi, "updateFork").mockRejectedValue(
    new Error("the origin's newest accepted version is now 3, not 2; review the update again"),
  );
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <ForkUpdateButton task={OWNED_FORK} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Update fork" }));
  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  await within(dialog).findByText("Update from origin v1 to v2");

  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  expect(await within(dialog).findByRole("alert")).toHaveTextContent("review the update again");
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["custom-benchmarks", expect.any(String)] });
});

it("rereads the update after a refusal, keeping only the copies it still offers", async () => {
  const newer: ForkUpdatePlan = {
    fromVersion: 1,
    toVersion: 3,
    files: [{ path: "tests/test.sh", source: "origin" }],
  };
  const plans = vi
    .spyOn(forkApi, "fetchForkUpdatePlan")
    .mockResolvedValueOnce(PLAN)
    .mockResolvedValueOnce(newer);
  const update = vi
    .spyOn(forkApi, "updateFork")
    .mockRejectedValueOnce(
      new Error("the origin's newest accepted version is now 3, not 2; review the update again"),
    )
    .mockResolvedValueOnce({ id: UPDATED, version: 4, state: "accepted" });

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("checkbox", { name: "Keep my copy of instruction.md" }));
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  await within(dialog).findByText("Update from origin v1 to v3");
  expect(within(dialog).getByRole("alert")).toHaveTextContent("review the update again");
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v3" }));

  await waitFor(() => expect(push).toHaveBeenCalledWith(taskPageHref(UPDATED)));
  expect(update).toHaveBeenLastCalledWith(FORK, 3, []);
  expect(plans).toHaveBeenCalledTimes(2);
});

it("sends the copies shown kept at the click, before the mutation's options catch up", /** Click Update before useMutation takes the reread plan's options. */ async () => {
  const newer: ForkUpdatePlan = { fromVersion: 1, toVersion: 3, files: [{ path: "tests/test.sh", source: "origin" }] };
  let reread: (plan: ForkUpdatePlan) => void = /** Replaced by the held reread's resolve. */ () => undefined;
  vi.spyOn(forkApi, "fetchForkUpdatePlan")
    .mockResolvedValueOnce(PLAN)
    .mockReturnValueOnce(new Promise(/** Hold the reread until the test releases it. */ (resolve) => { reread = resolve; }));
  const update = vi
    .spyOn(forkApi, "updateFork")
    .mockRejectedValueOnce(new Error("the origin's newest accepted version is now 3, not 2; review the update again"))
    .mockResolvedValueOnce({ id: UPDATED, version: 4, state: "accepted" });

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("checkbox", { name: "Keep my copy of instruction.md" }));
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));
  await within(dialog).findByRole("alert");
  // useMutation applies each render's options in an effect, so hold them back to click in that gap.
  const options = vi.spyOn(MutationObserver.prototype, "setOptions").mockImplementation(/** Skip the update. */ () => undefined);
  await act(/** Release the held reread with the newer plan. */ async () => reread(newer));
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v3" }));
  options.mockRestore();

  await waitFor(() => expect(push).toHaveBeenCalledWith(taskPageHref(UPDATED)));
  expect(update).toHaveBeenLastCalledWith(FORK, 3, []);
});

it("shows why the plan could not load", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ detail: "a newer version of this fork exists" }), { status: 409 }),
  ));
  render(<ForkUpdateButton task={OWNED_FORK} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Update fork" }));

  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  expect(await within(dialog).findByRole("alert")).toHaveTextContent("a newer version of this fork exists");
  expect(within(dialog).queryByRole("button", { name: "Update to v2" })).toBeNull();
});

it("stays on the page after the save when the opener asks to", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 3, state: "accepted" });
  const saved = vi.fn();
  render(<ForkUpdateDialog taskId={FORK} onClose={vi.fn()} onSaved={saved} />, { wrapper: providers });

  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  fireEvent.click(await within(dialog).findByRole("button", { name: "Update to v2" }));

  await waitFor(() => expect(saved).toHaveBeenCalled());
  expect(push).not.toHaveBeenCalled();
});

it("says the fork now follows the origin when the server kept its version", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: FORK, version: 1, state: "accepted" });
  const saved = vi.fn();
  render(<ForkUpdateDialog taskId={FORK} onClose={vi.fn()} onSaved={saved} />, { wrapper: providers });

  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  fireEvent.click(await within(dialog).findByRole("button", { name: "Update to v2" }));

  expect(await within(dialog).findByRole("status")).toHaveTextContent(
    "This version now follows origin v2 without a new version.",
  );
  expect(within(dialog).queryByRole("button", { name: "Update to v2" })).toBeNull();
  expect(saved).not.toHaveBeenCalled();
  expect(push).not.toHaveBeenCalled();
});

const A = "a0000000-0000-4000-8000-00000000000a";
const B = "b0000000-0000-4000-8000-00000000000b";
const C = "c0000000-0000-4000-8000-00000000000c";
const D = "d0000000-0000-4000-8000-00000000000d";
const BEHIND_FORKS: readonly BehindFork[] = [
  { taskId: A, org: "dev-contributor", name: "widget-fork", fromVersion: 1, toVersion: 2 },
  { taskId: B, org: "dev-contributor", name: "gadget-fork", fromVersion: 1, toVersion: 3 },
  { taskId: C, org: "dev-contributor", name: "sprocket-fork", fromVersion: 2, toVersion: 3 },
];
/** A plan from origin `fromVersion` to `toVersion` that changes one file, with no conflict. */
const CLEAN = (fromVersion: number, toVersion: number): ForkUpdatePlan => ({
  fromVersion,
  toVersion,
  files: [{ path: "tests/test.sh", source: "origin" }],
});

/** A promise and the function that settles it, for holding a request open. */
function held<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => undefined;
  const promise = new Promise<T>((settle) => {
    resolve = settle;
  });
  return { promise, resolve };
}

it("previews every behind member, then updates each with the origin's copy of each conflict", async () => {
  const lastPlan = held<ForkUpdatePlan>();
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockImplementation((taskId) =>
    taskId === A
      ? Promise.resolve(PLAN)
      : taskId === B
        ? Promise.reject(new Error("your draft of this fork has unsaved edits: save or discard your draft first"))
        : taskId === C
          ? lastPlan.promise
          : Promise.resolve(CLEAN(3, 4)),
  );
  const updatedD = "d0000000-0000-4000-8000-0000000000d4";
  const update = vi.spyOn(forkApi, "updateFork").mockImplementation((taskId) => {
    if (taskId === A) return Promise.resolve({ id: UPDATED, version: 2, state: "accepted" });
    if (taskId === D) return Promise.resolve({ id: updatedD, version: 5, state: "accepted" });
    return Promise.reject(new Error("the origin's newest accepted version is now 4, not 3; review the update again"));
  });
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const { container } = render(
    <QueryClientProvider client={client}>
      <UpdateAllDialog
        forks={[
          ...BEHIND_FORKS,
          { taskId: D, org: "dev-contributor", name: "doohickey-fork", fromVersion: 3, toVersion: 4 },
        ]}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(container.contains(dialog)).toBe(false);
  expect(within(dialog).getByText("dev-contributor/widget-fork")).toBeVisible();
  expect(within(dialog).getByText("v2 → v3")).toBeVisible();
  expect(await within(dialog).findByText("1 file both changed")).toBeVisible();
  expect(await within(dialog).findByText(/unsaved edits/)).toBeVisible();
  const updateAll = within(dialog).getByRole("button", { name: "Update all" });
  expect(updateAll).toBeDisabled();
  await act(async () => lastPlan.resolve(CLEAN(2, 3)));
  await waitFor(() => expect(updateAll).toBeEnabled());

  fireEvent.click(updateAll);

  expect(await within(dialog).findByText(/now 4, not 3/)).toBeVisible();
  expect(within(dialog).getByText("updated to v2")).toBeVisible();
  expect(await within(dialog).findByText("updated to v5")).toBeVisible();
  expect(update.mock.calls).toEqual([
    [A, 2, []],
    [C, 3, []],
    [D, 4, []],
  ]);
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["run-groups", expect.any(String)] }),
  );
  // The benchmark prefix refreshes both member rows and the behind list after the saves.
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["custom-benchmarks", "dev-contributor"] });
  // Use latest version reads its own query, so it must reread too or it offers stale versions.
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["run-group-retry-state", expect.any(String)] });
  // Each saved or refused member's preview workspace is invalidated, including preview refusals.
  for (const taskId of [A, B, C, D]) {
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: [queryKeys.previewWorkspace("", "")[0], taskId, expect.any(String)],
    });
  }
});

it("invalidates a preview-refused member's cached workspace when no member can be updated", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockRejectedValue(
    new Error("your draft of this fork has unsaved edits: save or discard your draft first"),
  );
  const update = vi.spyOn(forkApi, "updateFork");
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <UpdateAllDialog forks={BEHIND_FORKS.slice(1, 2)} onClose={vi.fn()} />
    </QueryClientProvider>,
  );

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(await within(dialog).findByText(/unsaved edits/)).toBeVisible();
  expect(within(dialog).getByRole("button", { name: "Update all" })).toBeDisabled();
  expect(update).not.toHaveBeenCalled();
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: [queryKeys.previewWorkspace("", "")[0], B, expect.any(String)],
    }),
  );
});

it("shows when a bulk update saves kept edits as a draft", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue({
    ...CLEAN(1, 4),
    files: [{ path: "solution/solve.sh", source: "fork" }],
  });
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({
    id: UPDATED,
    version: 5,
    state: "draft",
  });
  render(<UpdateAllDialog forks={BEHIND_FORKS.slice(0, 1)} onClose={vi.fn()} />, { wrapper: providers });

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  const updateAll = within(dialog).getByRole("button", { name: "Update all" });
  await waitFor(() => expect(updateAll).toBeEnabled());
  fireEvent.click(updateAll);

  expect(await within(dialog).findByText("updated to v5, a draft")).toBeVisible();
  expect(update).toHaveBeenCalledWith(A, 4, []);
});

it("shows a member the server kept as following the origin, with no new version", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(CLEAN(1, 2));
  vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: A, version: 1, state: "accepted" });
  render(<UpdateAllDialog forks={BEHIND_FORKS.slice(0, 1)} onClose={vi.fn()} />, { wrapper: providers });

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  const updateAll = within(dialog).getByRole("button", { name: "Update all" });
  await waitFor(() => expect(updateAll).toBeEnabled());
  fireEvent.click(updateAll);

  expect(await within(dialog).findByText("follows v2, no new version")).toBeVisible();
  expect(within(dialog).queryByText(/updated to/)).toBeNull();
});

/** Opens the bulk dialog from a button and unmounts it when Close is pressed. */
function UpdateAllOpener() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Update all to latest version
      </button>
      {open ? <UpdateAllDialog forks={BEHIND_FORKS} onClose={() => setOpen(false)} /> : null}
    </>
  );
}

it("aborts the pending preview when Close unmounts the bulk dialog", async () => {
  const first = Promise.withResolvers<ForkUpdatePlan>();
  const preview = vi.spyOn(forkApi, "fetchForkUpdatePlan").mockImplementation((_taskId, signal) => {
    signal?.addEventListener("abort", () => first.reject(new DOMException("Aborted", "AbortError")));
    return first.promise;
  });
  render(<UpdateAllOpener />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Update all to latest version" }));

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(preview).toHaveBeenCalledTimes(1);
  const signal = preview.mock.calls[0][1];
  expect(signal?.aborted).toBe(false);
  fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
  expect(signal?.aborted).toBe(true);
  await act(async () => {
    await first.promise.catch(() => undefined);
  });

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(preview.mock.calls.map(([taskId]) => taskId)).toEqual([A]);
});

it("starts no later preview when a completed request races with closing the bulk dialog", async () => {
  const first = Promise.withResolvers<ForkUpdatePlan>();
  const preview = vi.spyOn(forkApi, "fetchForkUpdatePlan").mockImplementation((_taskId, signal) =>
    signal?.aborted ? Promise.reject(signal.reason) : first.promise,
  );
  render(<UpdateAllOpener />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Update all to latest version" }));

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(preview).toHaveBeenCalledTimes(1);
  await act(async () => {
    first.resolve(CLEAN(1, 2));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
  });

  expect(preview.mock.calls[0][1]?.aborted).toBe(true);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(preview.mock.calls.map(([taskId]) => taskId)).toEqual([A]);
});

it("stops after the member in flight when the dialog closes", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockImplementation((taskId) =>
    Promise.resolve(CLEAN(1, taskId === A ? 2 : 3)),
  );
  const first = held<{ id: string; version: number; state: TaskState }>();
  const update = vi.spyOn(forkApi, "updateFork").mockReturnValueOnce(first.promise);
  /** Mounts the dialog until its Close is pressed, as the benchmark header does. */
  function Opener() {
    const [open, setOpen] = useState(true);
    return open ? <UpdateAllDialog forks={BEHIND_FORKS} onClose={() => setOpen(false)} /> : null;
  }
  render(<Opener />, { wrapper: providers });

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  const updateAll = within(dialog).getByRole("button", { name: "Update all" });
  await waitFor(() => expect(updateAll).toBeEnabled());
  fireEvent.click(updateAll);
  await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
  fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
  await act(async () => first.resolve({ id: UPDATED, version: 2, state: "accepted" }));

  expect(screen.queryByRole("dialog")).toBeNull();
  expect(update).toHaveBeenCalledTimes(1);
});

// The save must use the preview's version, not the stale list entry.
it("shows the version the preview found once the origin moved past the behind list", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(CLEAN(1, 3));
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 2, state: "accepted" });
  render(<UpdateAllDialog forks={BEHIND_FORKS.slice(0, 1)} onClose={vi.fn()} />, { wrapper: providers });

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(await within(dialog).findByText("v1 → v3")).toBeVisible();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update all" }));

  expect(await within(dialog).findByText("updated to v2")).toBeVisible();
  expect(within(dialog).getByText("v1 → v3")).toBeVisible();
  expect(update).toHaveBeenCalledWith(A, 3, []);
});

it("keeps an open dialog when a reread turns the update off, so a refusal's reason stays", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const client = new QueryClient();
  const stable = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { rerender } = render(<ForkUpdateButton task={OWNED_FORK} />, { wrapper: stable });
  fireEvent.click(screen.getByRole("button", { name: "Update fork" }));
  await within(screen.getByRole("dialog", { name: "Update fork" })).findByText("Update from origin v1 to v2");

  rerender(<ForkUpdateButton task={{ ...OWNED_FORK, isFork: false }} />);
  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  expect(within(dialog).getByText("Update from origin v1 to v2")).toBeTruthy();
  expect(screen.getAllByRole("button", { name: "Update to v2" }).every((b) => dialog.contains(b))).toBe(true);
});

it("closes the dialog as it opens the new version", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 2, state: "accepted" });

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  await waitFor(() => expect(push).toHaveBeenCalledWith(taskPageHref(UPDATED)));
  expect(screen.queryByRole("dialog", { name: "Update fork" })).toBeNull();
});

it.each(["Close", "Escape"])("keeps a pending update open when dismissed with %s", async (dismiss) => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const saved = Promise.withResolvers<{ id: string; version: number; state: TaskState }>();
  vi.spyOn(forkApi, "updateFork").mockReturnValue(saved.promise);

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));
  await within(dialog).findByRole("button", { name: "Updating…" });
  if (dismiss === "Close") fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
  else fireEvent.keyDown(dialog, { key: "Escape" });

  expect(screen.getByRole("dialog", { name: "Update fork" })).toBe(dialog);
  expect(within(dialog).getByRole("button", { name: "Close" })).toBeDisabled();
  expect(push).not.toHaveBeenCalled();
  saved.resolve({ id: UPDATED, version: 3, state: "accepted" });

  await waitFor(() => expect(push).toHaveBeenCalledWith(taskPageHref(UPDATED)));
  expect(screen.queryByRole("dialog", { name: "Update fork" })).toBeNull();
});

it.each(["Close", "Escape"])("allows dismissal with %s after an update fails", async (dismiss) => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  vi.spyOn(forkApi, "updateFork").mockRejectedValue(new Error("the origin changed"));

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));
  await within(dialog).findByRole("alert");
  expect(within(dialog).getByRole("button", { name: "Close" })).toBeEnabled();
  if (dismiss === "Close") fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
  else fireEvent.keyDown(dialog, { key: "Escape" });

  expect(screen.queryByRole("dialog", { name: "Update fork" })).toBeNull();
  expect(push).not.toHaveBeenCalled();
});

it("keeps the refusal shown when the reread plan fails to load", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan")
    .mockResolvedValueOnce(PLAN)
    .mockRejectedValueOnce(new Error("Could not load the update"));
  vi.spyOn(forkApi, "updateFork").mockRejectedValue(
    new Error("the origin's newest accepted version is now 3, not 2; review the update again"),
  );

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  expect(await within(dialog).findByText("Could not load the update")).toBeVisible();
  expect(within(dialog).getByText(/Update failed: .*now 3, not 2/)).toBeVisible();
});

/** Gives each measured member a production-shaped UUID. */
function progressForkId(index: number): string {
  return `00000000-0000-4000-8000-${index.toString(16).padStart(12, "0")}`;
}

it("renders only the member whose preview changes", async () => {
  let rowReads = 0;
  const forks: BehindFork[] = Array.from({ length: 100 }, (_, index) => ({
    taskId: progressForkId(index), name: `member-${index}`, fromVersion: 1, toVersion: 2,
    /** Counts rendered labels without depending on React's scheduling. */
    get org() { rowReads++; return "owner"; },
  }));
  const pending: ReturnType<typeof Promise.withResolvers<ForkUpdatePlan>>[] = [];
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockImplementation(() => {
    const answer = Promise.withResolvers<ForkUpdatePlan>();
    pending.push(answer);
    return answer.promise;
  });
  render(<UpdateAllDialog forks={forks} onClose={vi.fn()} />, { wrapper: providers });
  for (let index = 0; index < forks.length; index++) {
    expect(pending).toHaveLength(index + 1);
    await act(async () => pending[index].resolve(CLEAN(1, 3)));
  }
  expect(screen.getByRole("button", { name: "Update all" })).toBeEnabled();
  expect(rowReads).toBeLessThanOrEqual(forks.length * 2);
});

it("pages progress while previewing and saving every member, including offscreen members", async () => {
  const forks: BehindFork[] = Array.from({ length: 501 }, (_, index) => ({
    taskId: progressForkId(index), org: "owner", name: `member-${index}`, fromVersion: 1, toVersion: 2,
  }));
  const pending: ReturnType<typeof Promise.withResolvers<ForkUpdatePlan>>[] = [];
  const preview = vi.spyOn(forkApi, "fetchForkUpdatePlan").mockImplementation(() => {
    const answer = Promise.withResolvers<ForkUpdatePlan>();
    pending.push(answer);
    return answer.promise;
  });
  const lastSave = held<{ id: string; version: number; state: TaskState }>();
  const update = vi.spyOn(forkApi, "updateFork").mockImplementation((taskId) =>
    taskId === progressForkId(500) ? lastSave.promise : Promise.resolve({ id: UPDATED, version: 5, state: "accepted" }),
  );
  render(<UpdateAllDialog forks={forks} onClose={vi.fn()} />, { wrapper: providers });
  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(within(dialog).getAllByRole("listitem")).toHaveLength(500);
  fireEvent.click(within(dialog).getByRole("button", { name: "Next" }));
  expect(within(dialog).getByText("owner/member-500")).toBeVisible();
  expect(within(dialog).getByText("checking…")).toBeVisible();
  fireEvent.click(within(dialog).getByRole("button", { name: "Previous" }));
  for (let index = 0; index < forks.length; index++) {
    await act(async () => pending[index].resolve(index === 500 ? { ...PLAN, toVersion: 4 } : CLEAN(1, 3)));
  }
  expect(preview.mock.calls.map(([taskId]) => taskId)).toEqual(forks.map((fork) => fork.taskId));
  fireEvent.click(within(dialog).getByRole("button", { name: "Next" }));
  expect(within(dialog).getByText("v1 → v4")).toBeVisible();
  expect(within(dialog).getByText("1 file both changed")).toBeVisible();
  await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Update all" })));
  expect(within(dialog).getByText("updating…")).toBeVisible();
  expect(within(dialog).getByText("v1 → v4")).toBeVisible();
  expect(within(dialog).getByRole("button", { name: "Previous" })).toBeEnabled();
  fireEvent.click(within(dialog).getByRole("button", { name: "Previous" }));
  expect(within(dialog).getAllByText("updated to v5")).toHaveLength(500);
  expect(within(dialog).getByRole("button", { name: "Next" })).toBeEnabled();
  await act(async () => lastSave.resolve({ id: UPDATED, version: 6, state: "draft" }));
  fireEvent.click(within(dialog).getByRole("button", { name: "Next" }));
  expect(within(dialog).getByText("updated to v6, a draft")).toBeVisible();
  expect(within(dialog).getByText("v1 → v4")).toBeVisible();
  expect(within(dialog).getByRole("button", { name: "Updated" })).toBeDisabled();
  expect(update.mock.calls).toEqual(forks.map((fork, index) => [fork.taskId, index === 500 ? 4 : 3, []]));
});
