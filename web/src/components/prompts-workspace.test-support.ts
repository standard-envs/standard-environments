import { vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { BENCHMARK, DRAFT, TASK, listingWire } from "@/data/prompt-workspaces.test-support";

export const SKILL = "src/plugin/skills/review-orchestrator/SKILL.md";
export const OTHER_TASK = "f07f28e8-da90-4480-8e4e-f9d278a876f3";

/** A second, unedited task beside the fixture's edited one. */
export const twoTasks = (edited = true) =>
  listingWire({
    skills: [
      {
        folder: "review-orchestrator",
        path: "src/plugin/skills/review-orchestrator",
        files: [{ path: SKILL, size: 120, edited: false, changed_upstream: false, digest: null }],
      },
    ],
    tasks: [
      { ...listingWire().tasks[0], edited, instruction_edited: edited, ...(edited ? {} : { draft_id: null, revision_id: null, other_changes: [] }) },
      {
        task_id: OTHER_TASK,
        name: "dev-contributor/ge-002",
        folder: "evals/tasks/ge-002",
        path: "evals/tasks/ge-002/instruction.md",
        instruction_paths: ["evals/tasks/ge-002/instruction.md"],
        edited: false,
        instruction_edited: false,
        draft_id: null,
        revision_id: null,
        other_changes: [],
      },
    ],
  });

interface ViewWire {
  readonly open_paths: string[];
  readonly selected_task_ids: string[];
  readonly saved: boolean;
}

interface PromptCall {
  readonly method: string;
  readonly url: string;
  readonly body?: unknown;
}

/** Create isolated mutable API fixtures for a Prompts workspace test file. */
export function createPromptWorkspaceTestFixture() {
  const state: {
    listing: unknown;
    fileText: string;
    calls: PromptCall[];
    views: Map<string, ViewWire>;
    viewGate: Promise<void> | null;
  } = {
    listing: twoTasks(),
    fileText: "# Orchestrator\n",
    calls: [],
    views: new Map(),
    viewGate: null,
  };

  /** Resolve the benchmark id named by a prompt route. */
  const benchmarkOf = (url: string) => url.split("/custom-benchmarks/")[1]?.split("/")[0] ?? "";

  /** Seed saved ticks as if a prior visit stored them. */
  const remember = (open_paths: string[], benchmarkId = BENCHMARK, selected_task_ids: string[] = []) =>
    state.views.set(benchmarkId, { open_paths, selected_task_ids, saved: true });

  /** Read the files currently saved for a benchmark. */
  const savedOpen = (benchmarkId = BENCHMARK) => state.views.get(benchmarkId)?.open_paths ?? [];

  /** Install the prompts API stub and reset this file's fixture state. */
  function reset() {
    state.calls.length = 0;
    state.views.clear();
    state.viewGate = null;
    state.listing = twoTasks();
    state.fileText = "# Orchestrator\n";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = init?.method ?? "GET";
        state.calls.push({ method, url, body: init?.body });
        if (url.endsWith("/prompts") && method === "GET") {
          const view = state.views.get(benchmarkOf(url));
          return Response.json(view ? { ...(state.listing as object), view } : state.listing);
        }
        if (url.endsWith("/prompts/view") && method === "PUT") {
          await state.viewGate;
          const body = JSON.parse(String(init?.body)) as Omit<ViewWire, "saved">;
          state.views.set(benchmarkOf(url), { ...body, saved: true });
          return Response.json({ ...body, saved: true });
        }
        if (url.includes("/prompts/files/") && method === "GET") return new Response(state.fileText);
        if (url.includes("/prompts/files/") && method === "DELETE") return new Response(null, { status: 204 });
        if (url.includes("/prompts/files/") && method === "PUT") {
          return Response.json({ path: SKILL, edited: true, size: 4, draft_id: null });
        }
        if (url.endsWith("/prompts/instructions")) {
          return Response.json({
            items: [
              { task_id: TASK, path: "evals/tasks/ge-001/instruction.md", edited: true, reason: null, draft_id: DRAFT },
              {
                task_id: OTHER_TASK,
                path: "evals/tasks/ge-002/instruction.md",
                edited: false,
                reason: "the text to replace is not in this instruction",
                draft_id: null,
              },
            ],
          });
        }
        if (url.endsWith("/prompts/tree")) {
          return Response.json({
            commit: "a".repeat(40),
            entries: [
              { path: "src", kind: "folder", size: 0 },
              { path: "src/plugin/skills", kind: "folder", size: 0 },
              { path: "src/plugin/skills/review-orchestrator", kind: "folder", size: 0 },
              { path: SKILL, kind: "file", size: 120 },
              { path: "src/plugin/skills/review-security", kind: "folder", size: 0 },
              { path: "src/plugin/skills/review-security/SKILL.md", kind: "file", size: 90 },
            ],
          });
        }
        if (url.endsWith("/prompts/picks") && method === "PUT") {
          return Response.json(JSON.parse(String(init?.body)));
        }
        if (url.endsWith("/prompts/picks") && method === "DELETE") return new Response(null, { status: 204 });
        if (new URL(url, "http://x").pathname.endsWith("/prompts/pull-request/start")) {
          return Response.json({ authorize_url: "https://github.com/login/oauth/authorize?state=pr.x" });
        }
        if (url.endsWith("/prompts/overlays")) {
          return Response.json({
            committed_overlay_id: "1f0e2d3c-4b5a-4968-8776-655443322110",
            edited_overlay_id: "2a1b3c4d-5e6f-4a8b-9c0d-1e2f3a4b5c6d",
          });
        }
        return new Response("not stubbed", { status: 500 });
      }),
    );
  }

  /** Answer prompt listing requests with a controlled response. */
  function stubListing(answer: () => Promise<Response>): void {
    const base = vi.mocked(fetch).getMockImplementation()!;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
        String(input).endsWith("/prompts") && (init?.method ?? "GET") === "GET"
          ? answer()
          : base(input, init),
      ),
    );
  }

  return { state, remember, savedOpen, reset, stubListing };
}

/** Explicitly open a selected card before interacting with its file content. */
export async function openPromptEditor(path: string) {
  const open = screen.queryByRole("button", { name: `Open ${path}` });
  if (open) await userEvent.setup().click(open);
  else if (!screen.queryByRole("textbox", { name: `Edit ${path}` })) {
    await userEvent.setup().click(await screen.findByRole("button", { name: `Open ${path}` }));
  }
  return screen.findByRole("textbox", { name: `Edit ${path}` });
}
