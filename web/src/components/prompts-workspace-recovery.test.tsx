import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BENCHMARK, DRAFT, REVISION, TASK } from "@/data/prompt-workspaces.test-support";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { PromptsWorkspace } from "./prompts-workspace";
import { createPromptWorkspaceTestFixture, OTHER_TASK, SKILL, twoTasks } from "./prompts-workspace.test-support";

vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({ BenchmarkRunLauncher: () => <p>Run launcher</p> }));
const fixture = createPromptWorkspaceTestFixture();
const paths = ["evals/tasks/ge-001/steps/old-a/instruction.md", "evals/tasks/ge-001/steps/old-b/instruction.md"];
const currentPath = "evals/tasks/ge-001/steps/current/instruction.md";
const current = twoTasks(false);
const normal = { ...current, tasks: [{ ...current.tasks[0], task_id: OTHER_TASK, instruction_paths: [currentPath],
  edited: false, draft_id: null, revision_id: null, other_changes: [] }] };
const instructions = paths.map((path) => ({ path, size: 22, edited: true, changed_upstream: true,
  digest: `sha256:${"c".repeat(64)}`, folder: "evals/tasks/ge-001", task_id: TASK, draft_id: DRAFT, revision_id: REVISION }));
const conflict = { ...normal, rebase_conflict: { message: "Retained instruction edits block this reimport", import_id: null, instructions } };
let remaining = instructions;
let rejectDiscard = false;
let version = 0;
const recoveryCalls: { method: string; draft: string | null; revision: string | null }[] = [];

beforeEach(() => {
  fixture.reset();
  remaining = instructions;
  rejectDiscard = false;
  version = 0;
  recoveryCalls.length = 0;
  fixture.state.listing = conflict;
  fixture.state.fileText = "Retained old instruction";
  const base = vi.mocked(fetch).getMockImplementation()!;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const path = decodeURIComponent(url.split("/prompts/files/")[1] ?? "");
    const method = init?.method ?? "GET";
    if (paths.includes(path)) {
      const headers = new Headers(init?.headers);
      const expected = (fixture.state.listing as typeof conflict).rebase_conflict?.instructions.find((item) => item.path === path);
      recoveryCalls.push({ method, draft: headers.get("X-Prompt-Draft-Id"), revision: headers.get("X-Prompt-Revision-Id") });
      if (!expected || headers.get("X-Prompt-Draft-Id") !== expected.draft_id || headers.get("X-Prompt-Revision-Id") !== expected.revision_id) {
        return Response.json({ detail: "Retained instruction version changed" }, { status: 409 });
      }
    }
    if (paths.includes(path) && init?.method === "DELETE") {
      if (rejectDiscard) return Response.json({ detail: "Discard refused" }, { status: 409 });
      remaining = remaining.filter((item) => item.path !== path);
      if (path === paths[0]) fixture.state.fileText = "Refreshed remaining instruction";
      fixture.state.listing = remaining.length ? { ...conflict, rebase_conflict: { ...conflict.rebase_conflict, instructions: remaining } } : normal;
    }
    if (paths.includes(path) && init?.method === "PUT") {
      fixture.state.fileText = String(init.body);
      const revision = `7c2e4a91-3b5d-4f6e-8a1c-${String(++version).padStart(12, "0")}`;
      remaining = remaining.map((item) => ({ ...item, revision_id: revision }));
      fixture.state.listing = { ...conflict, rebase_conflict: { ...conflict.rebase_conflict, instructions: remaining } };
      await base(input, init);
      return Response.json({ path, edited: true, size: fixture.state.fileText.length, draft_id: DRAFT, revision_id: revision });
    }
    return base(input, init);
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** Start from an empty query cache to exercise a fresh page, not an already-loaded workspace. */
function mount(readOnly = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { client, ...render(<QueryClientProvider client={client}><PromptsWorkspace benchmarkId={BENCHMARK}
    devUserId="dev-contributor" onLaunched={vi.fn()} readOnly={readOnly} /></QueryClientProvider>) };
}

/** Conflict recovery cannot expose runnable current controls or persist retained paths as normal picks. */
it("loads a recovery-only workspace and saves retained old instructions", async () => {
  fixture.remember([SKILL, paths[0]], BENCHMARK, [TASK]);
  const { client } = mount();
  const normalFileKey = promptWorkspaceKeys.file("dev-contributor", BENCHMARK, paths[0]);
  client.setQueryDefaults(normalFileKey, { staleTime: 30_000 });
  client.setQueryData(normalFileKey, "Current task bytes must not appear as retained content");
  expect(await screen.findByRole("alert")).toHaveTextContent("Retained instruction edits block this reimport");
  expect(screen.getByText(/previous import/i)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Pick prompts" })).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Run the edits" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /pull request/i })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Apply to .*instructions/ })).not.toBeInTheDocument();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: `Open ${paths[0]}` }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${paths[0]}` });
  await waitFor(() => expect(editor).toHaveValue("Retained old instruction"));
  await user.type(editor, " with a correction");
  const list = screen.getByRole("list", { name: "Retained instruction edits" });
  expect(within(list).getByRole("button", { name: `Discard ${paths[0]}` })).toBeDisabled();
  const card = screen.getByRole("region", { name: paths[0] });
  expect(within(card).getByRole("button", { name: `Close ${paths[0]}` })).toBeDisabled();
  rejectDiscard = true;
  await user.click(within(card).getByRole("button", { name: `Discard ${paths[0]}` }));
  expect(await within(card).findByRole("alert")).toHaveTextContent("Discard refused");
  expect(editor).toHaveValue("Retained old instruction with a correction");
  await user.click(within(card).getByRole("button", { name: `Save ${paths[0]}` }));
  await waitFor(() => expect(fixture.state.calls).toContainEqual(expect.objectContaining({ method: "PUT", body: "Retained old instruction with a correction" })));
  await waitFor(() => expect(within(card).queryByText("unsaved")).not.toBeInTheDocument());
  expect(fixture.state.calls.some(({ method, url }) => method === "PUT" && url.endsWith("/prompts/view"))).toBe(false);
  expect(screen.queryByRole("region", { name: "Run the edits" })).not.toBeInTheDocument();
  await user.type(editor, " again");
  await user.click(within(card).getByRole("button", { name: `Save ${paths[0]}` }));
  await waitFor(() => expect(within(card).queryByText("unsaved")).not.toBeInTheDocument());
  expect(recoveryCalls.filter(({ method }) => method === "PUT").map(({ revision }) => revision)).toEqual([
    REVISION, "7c2e4a91-3b5d-4f6e-8a1c-000000000001",
  ]);
});

/** Discard refetches partial recovery and the last discard restores a normal freshly loaded workspace. */
it("keeps recovery across reload and restores current instructions after the last discard", async () => {
  const user = userEvent.setup();
  const first = mount();
  await user.click(await screen.findByRole("button", { name: `Open ${paths[1]}` }));
  await screen.findByRole("textbox", { name: `Edit ${paths[1]}` });
  await user.click(screen.getByRole("button", { name: `Close ${paths[1]}` }));
  await user.click(await screen.findByRole("button", { name: `Open ${paths[0]}` }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${paths[0]}` });
  await user.type(editor, " unsaved");
  await user.click(within(screen.getByRole("region", { name: paths[0] })).getByRole("button", { name: `Discard ${paths[0]}` }));
  await waitFor(() => expect(screen.queryByRole("button", { name: `Open ${paths[0]}` })).not.toBeInTheDocument());
  await user.click(screen.getByRole("button", { name: `Open ${paths[1]}` }));
  await waitFor(() => expect(screen.getByRole("textbox", { name: `Edit ${paths[1]}` })).toHaveValue("Refreshed remaining instruction"));
  first.unmount();
  first.client.clear();
  mount();
  await user.click(await screen.findByRole("button", { name: `Discard ${paths[1]}` }));
  expect(await screen.findByRole("button", { name: "Pick prompts" })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Run the edits" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: `Open ${paths[1]}` })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Open steps/current/instruction.md" })).toBeInTheDocument();
  expect(fixture.state.calls.filter(({ method, url }) => method === "GET" && url.endsWith("/prompts")).length).toBeGreaterThanOrEqual(4);
});

/** A reimport conflict temporarily hides existing normal editors without losing their unsaved text. */
it("preserves a normal editor buffer while retained drafts are recovered", async () => {
  fixture.state.listing = normal;
  const user = userEvent.setup();
  const { client } = mount();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await user.type(editor, " unsaved normal edit");
  fixture.state.listing = conflict;
  await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK) }); });
  await waitFor(() => expect(screen.queryByRole("textbox", { name: `Edit ${SKILL}` })).not.toBeInTheDocument());
  for (const path of paths) await user.click(await screen.findByRole("button", { name: `Discard ${path}` }));
  expect(await screen.findByRole("textbox", { name: `Edit ${SKILL}` })).toHaveValue("Retained old instruction unsaved normal edit");
});

/** Archived or unauthorized workspace callers can inspect retained drafts without mutation controls. */
it("keeps retained recovery instructions read-only when the workspace is read-only", async () => {
  fixture.state.listing = { ...conflict, rebase_conflict: { ...conflict.rebase_conflict, instructions: [{ ...instructions[0], digest: null, size: 0 }] } };
  fixture.state.fileText = "";
  mount(true);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: `Open ${paths[0]}` }));
  expect(await screen.findByRole("textbox", { name: `Edit ${paths[0]}` })).toHaveAttribute("readonly");
  expect(screen.getByRole("textbox", { name: `Edit ${paths[0]}` })).toHaveValue("");
  expect(screen.getByText("deleted in retained draft")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: `Save ${paths[0]}` })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: `Discard ${paths[0]}` })).not.toBeInTheDocument();
});

/** A different tab clearing retained edits cannot drop this tab's unsaved recovery text. */
it("preserves dirty recovery text when a background refresh clears the conflict", async () => {
  const { client } = mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: `Open ${paths[0]}` }));
  await user.type(await screen.findByRole("textbox", { name: `Edit ${paths[0]}` }), " unsaved recovery edit");
  fixture.state.listing = normal;
  await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK) }); });
  await waitFor(() => {
    const retained = screen.getByRole("region", { name: paths[0] });
    expect(within(retained).getByRole("button", { name: `Save ${paths[0]}` })).toBeDisabled();
  });
  const card = screen.getByRole("region", { name: paths[0] });
  expect(within(card).getByRole("textbox", { name: `Edit ${paths[0]}` })).toHaveValue("Retained old instruction unsaved recovery edit");
  expect(screen.queryByRole("button", { name: "Pick prompts" })).not.toBeInTheDocument();
  expect(within(card).getByText(/cannot be saved to the current task/)).toBeInTheDocument();
  await user.click(within(card).getByRole("button", { name: `Discard ${paths[0]}` }));
  expect(await screen.findByRole("button", { name: "Pick prompts" })).toBeInTheDocument();
  expect(fixture.state.calls.some(({ method }) => method === "DELETE")).toBe(false);
});

/** Background edits keep an unsaved recovery buffer bound to its original version until locally discarded. */
it("does not rebind a dirty recovery buffer to a background revision", async () => {
  const { client } = mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: `Open ${paths[0]}` }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${paths[0]}` });
  await user.type(editor, " local change");
  const changed = "7c2e4a91-3b5d-4f6e-8a1c-000000000099";
  fixture.state.fileText = "Other tab's retained correction";
  remaining = instructions.map((item) => ({ ...item, revision_id: changed }));
  fixture.state.listing = { ...conflict, rebase_conflict: { ...conflict.rebase_conflict, instructions: remaining } };
  await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK) }); });
  const card = screen.getByRole("region", { name: paths[0] });
  await waitFor(() => expect(within(card).getByRole("button", { name: `Save ${paths[0]}` })).toBeDisabled());
  expect(editor).toHaveValue("Retained old instruction local change");
  expect(recoveryCalls.some(({ method, revision }) => method === "GET" && revision === changed)).toBe(false);
  await user.click(within(card).getByRole("button", { name: `Discard ${paths[0]}` }));
  await waitFor(() => expect(editor).toHaveValue("Other tab's retained correction"));
  expect(recoveryCalls.some(({ method }) => method === "DELETE")).toBe(false);
  await user.type(editor, " reviewed");
  await user.click(within(card).getByRole("button", { name: `Save ${paths[0]}` }));
  await waitFor(() => expect(recoveryCalls.some(({ method, revision }) => method === "PUT" && revision === changed)).toBe(true));
});

/** A locally edited step removed from the next manifest stays copyable without permitting rejected writes. */
it("keeps a dropped undeclared step buffer read-only with local discard", async () => {
  fixture.state.listing = normal;
  fixture.state.fileText = "Current step instruction";
  const base = vi.mocked(fetch).getMockImplementation()!;
  let dropped = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (dropped && String(input).endsWith(`/prompts/files/${currentPath}`) && (init?.method ?? "GET") === "GET") {
      return Response.json({ detail: "This instruction is no longer declared" }, { status: 409 });
    }
    return base(input, init);
  }));
  const { client } = mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Open steps/current/instruction.md" }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${currentPath}` });
  await user.type(editor, " unsaved correction");
  dropped = true;
  fixture.state.listing = { ...normal, tasks: [{ ...normal.tasks[0], instruction_paths: ["evals/tasks/ge-001/steps/remaining/instruction.md"] }] };
  await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK) }); });
  await waitFor(() => expect(editor).toHaveAttribute("readonly"));
  const card = screen.getByRole("region", { name: currentPath });
  expect(editor).toHaveValue("Current step instruction unsaved correction");
  expect(within(card).getByRole("button", { name: `Save ${currentPath}` })).toBeDisabled();
  expect(within(card).getByRole("status")).toHaveTextContent("no longer declared");
  await user.type(editor, " cannot add more");
  expect(editor).toHaveValue("Current step instruction unsaved correction");
  await user.click(within(card).getByRole("button", { name: `Discard ${currentPath}` }));
  await waitFor(() => expect(screen.queryByRole("textbox", { name: `Edit ${currentPath}` })).not.toBeInTheDocument());
  expect(fixture.state.calls.some(({ method, url }) => ["PUT", "DELETE"].includes(method) && url.endsWith(`/prompts/files/${currentPath}`))).toBe(false);
  expect(screen.getByRole("button", { name: "Open steps/remaining/instruction.md" })).toBeInTheDocument();
});

/** Unselecting an ordinary saved edit preserves local text without reopening writes outside the current picks. */
it.each([{ kind: "skill", path: SKILL }, { kind: "template", path: normal.files[0]!.path }])(
  "keeps an unselected ordinary $kind buffer read-only and retains explicit saved-edit discard",
  async ({ kind, path }) => {
    const original = kind === "skill" ? normal.skills[0]!.files[0]! : normal.files[0]!;
    const savedFile = { ...original, edited: true, digest: `sha256:${"d".repeat(64)}` };
    fixture.state.fileText = "Saved ordinary edit";
    fixture.state.listing = { ...normal,
      skills: normal.skills.map((skill) => ({ ...skill, files: skill.files.map((file) => file.path === path ? savedFile : file) })),
      files: normal.files.map((file) => file.path === path ? savedFile : file),
    };
    const base = vi.mocked(fetch).getMockImplementation()!;
    let unselected = false;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (unselected && String(input).endsWith(`/prompts/files/${path}`) && (init?.method ?? "GET") === "GET") {
        return Response.json({ detail: "This file is outside the current picks" }, { status: 409 });
      }
      return base(input, init);
    }));
    const { client } = mount();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("checkbox", { name: path }));
    const editor = await screen.findByRole("textbox", { name: `Edit ${path}` });
    await waitFor(() => expect(editor).toHaveValue("Saved ordinary edit"));
    await user.type(editor, " unsaved correction");
    unselected = true;
    fixture.state.listing = { ...normal, picked: true,
      roots: { skills: kind === "skill" ? [] : normal.roots.skills, files: kind === "template" ? [] : normal.roots.files },
      skills: kind === "skill" ? [] : normal.skills,
      files: normal.files.filter((file) => file.path !== path), unlisted: [savedFile],
    };
    await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK) }); });
    await waitFor(() => expect(editor).toHaveAttribute("readonly"));
    const card = screen.getByRole("region", { name: path });
    expect(editor).toHaveValue("Saved ordinary edit unsaved correction");
    expect(within(card).getByRole("button", { name: `Save ${path}` })).toBeDisabled();
    await user.type(editor, " cannot add more");
    expect(editor).toHaveValue("Saved ordinary edit unsaved correction");
    await user.click(within(card).getByRole("button", { name: `Discard ${path}` }));
    await waitFor(() => expect(screen.queryByRole("textbox", { name: `Edit ${path}` })).not.toBeInTheDocument());
    expect(fixture.state.calls.some(({ method, url }) => ["PUT", "DELETE"].includes(method) && url.endsWith(`/prompts/files/${path}`))).toBe(false);
    const unlisted = screen.getByRole("region", { name: "Edits not in this listing" });
    expect(within(unlisted).queryByRole("button", { name: `Open ${path}` })).not.toBeInTheDocument();
    await user.click(within(unlisted).getByRole("button", { name: `Discard ${path}` }));
    await waitFor(() => expect(fixture.state.calls.some(({ method, url }) => method === "DELETE" && url.endsWith(`/prompts/files/${path}`))).toBe(true));
  },
);
