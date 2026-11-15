import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { ForkUpdatePlan } from "@/contracts";
import * as forkApi from "@/data/custom-benchmarks-client";
import { taskPageHref } from "@/lib/task-links";

import { ForkUpdateButton } from "./fork-update";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const FORK = "f0000000-0000-4000-8000-00000000000f";
const UPDATED = "f0000000-0000-4000-8000-0000000000f3";
const BEHIND = { version: 1, latestVersion: 2, canUpdate: true } as const;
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
});

/** Renders the button in a fresh query client, as the task page and tables mount it. */
function providers({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

/** Opens the dialog over the fork and returns it once the plan has loaded. */
async function openDialog(): Promise<HTMLElement> {
  render(<ForkUpdateButton taskId={FORK} origin={BEHIND} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Update to v2" }));
  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  await within(dialog).findByText("Update from origin v1 to v2");
  return dialog;
}

it("shows nothing unless the server says this owner may update", () => {
  const { rerender } = render(
    <ForkUpdateButton taskId={FORK} origin={{ ...BEHIND, canUpdate: false }} />,
    { wrapper: providers },
  );
  expect(screen.queryByRole("button")).toBeNull();
  rerender(<ForkUpdateButton taskId={FORK} origin={{ version: 2, latestVersion: null, canUpdate: true }} />);
  expect(screen.queryByRole("button")).toBeNull();
  rerender(<ForkUpdateButton taskId={FORK} origin={null} />);
  expect(screen.queryByRole("button")).toBeNull();
});

it("opens the dialog on the page body, outside the header that would clip it", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const { container } = render(<ForkUpdateButton taskId={FORK} origin={BEHIND} />, {
    wrapper: providers,
  });
  fireEvent.click(screen.getByRole("button", { name: "Update to v2" }));

  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  await within(dialog).findByText("Update from origin v1 to v2");
  expect(container.contains(dialog)).toBe(false);
  expect(document.body.contains(dialog)).toBe(true);
});

it("lists each file's source and takes the origin's copy of a conflict by default", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 3 });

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
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 3 });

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
  const update = vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 3 });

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
      <ForkUpdateButton taskId={FORK} origin={BEHIND} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Update to v2" }));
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
    .mockResolvedValueOnce({ id: UPDATED, version: 4 });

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

it("shows why the plan could not load", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockRejectedValue(
    new Error("a newer version of this fork exists"),
  );
  render(<ForkUpdateButton taskId={FORK} origin={BEHIND} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Update to v2" }));

  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  expect(await within(dialog).findByRole("alert")).toHaveTextContent("a newer version of this fork exists");
  expect(within(dialog).queryByRole("button", { name: "Update to v2" })).toBeNull();
});

it("keeps an open dialog when a reread turns the update off, so a refusal's reason stays", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const client = new QueryClient();
  const stable = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { rerender } = render(<ForkUpdateButton taskId={FORK} origin={BEHIND} />, { wrapper: stable });
  fireEvent.click(screen.getByRole("button", { name: "Update to v2" }));
  await within(screen.getByRole("dialog", { name: "Update fork" })).findByText("Update from origin v1 to v2");

  rerender(<ForkUpdateButton taskId={FORK} origin={{ ...BEHIND, canUpdate: false }} />);
  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  expect(within(dialog).getByText("Update from origin v1 to v2")).toBeTruthy();
  expect(screen.getAllByRole("button", { name: "Update to v2" }).every((b) => dialog.contains(b))).toBe(true);
});

it("closes the dialog as it opens the new version", async () => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  vi.spyOn(forkApi, "updateFork").mockResolvedValue({ id: UPDATED, version: 2 });

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));

  await waitFor(() => expect(push).toHaveBeenCalledWith(taskPageHref(UPDATED)));
  expect(screen.queryByRole("dialog", { name: "Update fork" })).toBeNull();
});

it.each(["Close", "Escape"])("keeps a pending update open when dismissed with %s", async (dismiss) => {
  vi.spyOn(forkApi, "fetchForkUpdatePlan").mockResolvedValue(PLAN);
  const saved = Promise.withResolvers<{ id: string; version: number }>();
  vi.spyOn(forkApi, "updateFork").mockReturnValue(saved.promise);

  const dialog = await openDialog();
  fireEvent.click(within(dialog).getByRole("button", { name: "Update to v2" }));
  await within(dialog).findByRole("button", { name: "Updating…" });
  if (dismiss === "Close") fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
  else fireEvent.keyDown(dialog, { key: "Escape" });

  expect(screen.getByRole("dialog", { name: "Update fork" })).toBe(dialog);
  expect(within(dialog).getByRole("button", { name: "Close" })).toBeDisabled();
  expect(push).not.toHaveBeenCalled();
  saved.resolve({ id: UPDATED, version: 3 });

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
