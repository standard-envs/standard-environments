import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { API_BASE_URL } from "@/lib/api-base";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { AgentTraces } from "./agent-traces";

const USER = identityStore.PRESETS.contributor.userId;
const WORKFLOW = "f0000000-0000-4000-8000-000000000001";
const [EVALS, TOOLS] = ["50000000-0000-4000-8000-000000000001", "50000000-0000-4000-8000-000000000002"];
const LINK = { full_name: "acme/evals", folder: "evals/web", linked_at: "2026-12-22T10:00:00Z", source_id: EVALS };

/** A connected repository as `GET /repo-sources` lists it. */
function source(sourceId: string, fullName: string) {
  return {
    source_id: sourceId, installation_id: 11, github_repo_id: 22, full_name: fullName, default_branch: "main",
    manifest_path: "se.toml", created_at: "2026-12-01T10:00:00Z", benchmarks: [],
  };
}

const TREE = {
  commit: "c".repeat(40), truncated: false,
  paths: ["README.md", "evals/web/task.toml", "evals/cli/task.toml"],
  sizes: { "README.md": 10, "evals/web/task.toml": 20, "evals/cli/task.toml": 30 },
};

/** Mount the workflow list over an API whose one workflow answers *refinement*, returning its writes.
 *  *answer* stands in for the API's answer to a write. */
function renderWorkflow({ refinement, owner = USER, sources = [source(EVALS, "acme/evals"), source(TOOLS, "acme/tools")], tree = [200, TREE], answer }: {
  refinement?: unknown;
  owner?: string;
  sources?: unknown[];
  tree?: [number, unknown];
  answer?: () => Promise<Response>;
}) {
  const folder = { folder_id: WORKFLOW, owner_id: owner, name: "Nightly", created_at: "2026-12-04T10:00:00Z" };
  const writes: [string, string, unknown][] = [];
  const reads: Record<string, [number, unknown]> = {
    "/trace-folders": [200, [folder]],
    [`/trace-folders/${WORKFLOW}`]: [200, { ...folder, groups: [], refinement }],
    [`/workflows/${WORKFLOW}/lanes`]: [200, { lanes: [] }],
    "/repo-sources": [200, sources],
    [`/repo-sources/${EVALS}/tree`]: tree,
    [`/repo-sources/${TOOLS}/tree`]: tree,
  };
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit = {}) => {
    const path = url.slice(API_BASE_URL.length);
    if (init.method && init.method !== "GET") {
      const link = init.body ? JSON.parse(String(init.body)) : null;
      writes.push([init.method, path, link]);
      if (answer) return answer();
      const repository = link && { ...LINK, ...link, full_name: link.source_id === TOOLS ? "acme/tools" : "acme/evals" };
      reads[`/trace-folders/${WORKFLOW}`] = [200, { ...folder, groups: [], refinement: { repository } }];
      return repository ? Response.json(repository) : new Response(null, { status: 204 });
    }
    const [status, body] = reads[path] ?? [500, { detail: `unplanned ${path}` }];
    return Response.json(body, { status });
  }));
  const { Wrapper } = liveWrapper();
  render(<AgentTraces />, { wrapper: Wrapper });
  return { writes, row: () => screen.findByRole("listitem", { name: "Nightly" }) };
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([null, undefined])("draws nothing about repositories when refinement is %s", async (refinement) => {
  const { row } = renderWorkflow({ refinement });
  expect(await within(await row()).findByText("No runs yet.")).toBeInTheDocument();
  expect(within(await row()).queryByText(/repository/i)).toBeNull();
});

it("links the picked repository and folder, and then shows them", async () => {
  const user = userEvent.setup();
  const { writes, row } = renderWorkflow({ refinement: { repository: null } });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Link a repository" }));
  await user.selectOptions(await workflow.findByLabelText("Connected repository"), "acme/tools");
  await user.click(await workflow.findByRole("button", { name: /^▸\s*evals\/$/ }));
  await user.click(workflow.getByRole("button", { name: "Use folder evals/web" }));
  expect(await workflow.findByText("acme/tools · evals/web")).toBeInTheDocument();
  expect(workflow.queryByLabelText("Connected repository")).toBeNull();
  expect(writes).toEqual([["PUT", `/workflows/${WORKFLOW}/repository`, { source_id: TOOLS, folder: "evals/web" }]]);
});

it("says a cut-short tree has no folders to pick and still links the whole repository", async () => {
  const user = userEvent.setup();
  const { writes, row } = renderWorkflow({
    refinement: { repository: LINK }, tree: [200, { ...TREE, truncated: true, paths: [], sizes: {} }],
  });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  expect(await workflow.findByText(/GitHub lists only part/)).toBeInTheDocument();
  expect(workflow.queryByLabelText("Search source paths")).toBeNull();
  await user.click(workflow.getByRole("button", { name: "Use the whole repository" }));
  await waitFor(() => expect(writes).toEqual([["PUT", `/workflows/${WORKFLOW}/repository`, { source_id: EVALS, folder: "" }]]));
});

it("shows top-level folders like plugins/ on page 1 when evals/ has over 500 files", async () => {
  const user = userEvent.setup();
  const evalFiles = Array.from({ length: 550 }, (_, n) => `evals/suite/file-${String(n).padStart(3, "0")}.toml`);
  const paths = [...evalFiles, "plugins/rex-agent-team/plugin.json", "README.md"];
  const { writes, row } = renderWorkflow({
    refinement: { repository: LINK },
    tree: [200, { ...TREE, paths, sizes: {} }],
  });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  expect(await workflow.findByText("1–4 of 4 folders")).toBeInTheDocument();
  expect(workflow.getByLabelText("Search source paths").closest("aside")).toHaveClass("bg-panel", "rounded-md");
  expect(workflow.getByRole("button", { name: "Use folder plugins" })).toBeInTheDocument();
  await user.click(workflow.getByRole("button", { name: /^▸\s*plugins\/$/ }));
  await user.click(workflow.getByRole("button", { name: "Use folder plugins/rex-agent-team" }));
  await waitFor(() => expect(writes).toEqual([["PUT", `/workflows/${WORKFLOW}/repository`, { source_id: EVALS, folder: "plugins/rex-agent-team" }]]));
});

it("keeps top-level folders like plugins/ on page 1 even when evals/ has over 500 subfolders", async () => {
  const user = userEvent.setup();
  const evalDirs = Array.from({ length: 550 }, (_, n) => `evals/task-${String(n).padStart(3, "0")}/task.toml`);
  const paths = [...evalDirs, "plugins/rex-agent-team/plugin.json"];
  const { writes, row } = renderWorkflow({
    refinement: { repository: LINK },
    tree: [200, { ...TREE, paths, sizes: {} }],
  });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  expect(await workflow.findByText("1–500 of 553 folders")).toBeInTheDocument();
  expect(workflow.getByRole("button", { name: "Use folder plugins" })).toBeInTheDocument();
  await user.type(workflow.getByLabelText("Search source paths"), "rex-agent-team");
  expect(await workflow.findByText("1–1 of 1 matches · 553 folders total")).toBeInTheDocument();
  await user.click(workflow.getByRole("button", { name: /^▸\s*plugins\/$/ }));
  await user.click(workflow.getByRole("button", { name: "Use folder plugins/rex-agent-team" }));
  await waitFor(() => expect(writes).toEqual([["PUT", `/workflows/${WORKFLOW}/repository`, { source_id: EVALS, folder: "plugins/rex-agent-team" }]]));
});

it("offers the folder, not the file, when folders are nested too deeply for a tree", async () => {
  const user = userEvent.setup();
  const folder = Array.from({ length: 2100 }, () => "d").join("/");
  const { writes, row } = renderWorkflow({
    refinement: { repository: LINK }, tree: [200, { ...TREE, paths: [`${folder}/one.py`, `${folder}/two.py`], sizes: {} }],
  });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  const next = await workflow.findByRole("button", { name: "Next folders" });
  while (!next.hasAttribute("disabled")) await user.click(next);
  expect(workflow.queryByTitle(/\.py$/)).toBeNull();
  await user.click(workflow.getByTitle(folder));
  await waitFor(() => expect(writes).toEqual([["PUT", `/workflows/${WORKFLOW}/repository`, { source_id: EVALS, folder }]]));
});

it("offers the folders above a deeply nested one too", async () => {
  const user = userEvent.setup();
  const paths = Array.from({ length: 500 }, (_, n) => `evals/set${n}/a/b/c/task.toml`);
  const { writes, row } = renderWorkflow({ refinement: { repository: LINK }, tree: [200, { ...TREE, paths, sizes: {} }] });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  expect(await workflow.findByText("1–500 of 2001 folders")).toBeInTheDocument();
  await user.click(workflow.getByRole("button", { name: "Use folder evals" }));
  await waitFor(() => expect(writes).toEqual([["PUT", `/workflows/${WORKFLOW}/repository`, { source_id: EVALS, folder: "evals" }]]));
});

it("pages folders shallowest-first across deep trees, filters folders only, and resets on search", async () => {
  const user = userEvent.setup();
  const paths = Array.from({ length: 500 }, (_, n) => `r${n}/a/b/c/task.toml`);
  const { writes, row } = renderWorkflow({ refinement: { repository: LINK }, tree: [200, { ...TREE, paths, sizes: {} }] });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  expect(await workflow.findByText("1–500 of 2000 folders")).toBeInTheDocument();
  expect(workflow.getByRole("button", { name: "Use folder r125" })).toBeInTheDocument();
  const next = workflow.getByRole("button", { name: "Next folders" });
  await user.click(next);
  await user.click(next);
  await user.click(next);
  expect(await workflow.findByText("1501–2000 of 2000 folders")).toBeInTheDocument();
  expect(next).toBeDisabled();
  await user.type(workflow.getByLabelText("Search source paths"), "k");
  expect(await workflow.findByText("0–0 of 0 matches · 2000 folders total")).toBeInTheDocument();
  expect(workflow.getByText("No folders match.")).toBeInTheDocument();
  await user.clear(workflow.getByLabelText("Search source paths"));
  await user.type(workflow.getByLabelText("Search source paths"), "r125");
  expect(await workflow.findByText("1–4 of 4 matches · 2000 folders total")).toBeInTheDocument();
  await user.click(workflow.getByRole("button", { name: "Use folder r125" }));
  await waitFor(() => expect(writes).toEqual([["PUT", `/workflows/${WORKFLOW}/repository`, { source_id: EVALS, folder: "r125" }]]));
});

it("says so when a repository has no folders", async () => {
  const user = userEvent.setup();
  const { row } = renderWorkflow({
    refinement: { repository: LINK },
    tree: [200, { ...TREE, paths: ["README.md", "se.toml"], sizes: { "README.md": 10, "se.toml": 20 } }],
  });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  expect(await workflow.findByText("0–0 of 0 folders")).toBeInTheDocument();
  expect(workflow.getByText("This repository has no folders.")).toBeInTheDocument();
});

it("keeps the folder list as it is while a link is being saved, and sends it once", async () => {
  const user = userEvent.setup();
  const { writes, row } = renderWorkflow({ refinement: { repository: LINK }, answer: () => new Promise(() => {}) });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  await user.click(await workflow.findByRole("button", { name: "Use folder evals" }));
  await waitFor(() => expect(workflow.getByRole("button", { name: "Unlink" })).toBeDisabled());
  await user.click(workflow.getByRole("button", { name: "Use folder evals" }));
  expect(writes).toHaveLength(1);
});

it("drops a failed save's message when the picker is closed", async () => {
  const user = userEvent.setup();
  const { row } = renderWorkflow({
    refinement: { repository: LINK }, answer: async () => Response.json({ detail: "repository not found" }, { status: 404 }),
  });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  await user.click(await workflow.findByRole("button", { name: "Use the whole repository" }));
  expect(await workflow.findByRole("alert")).toHaveTextContent("repository not found");
  await user.click(workflow.getByRole("button", { name: "Cancel" }));
  expect(workflow.queryByRole("alert")).toBeNull();
});

it("says the repository request failed when a failed save gives no reason", async () => {
  const user = userEvent.setup();
  const { row } = renderWorkflow({ refinement: { repository: LINK }, answer: async () => new Response("<html>", { status: 502 }) });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Unlink" }));
  expect(await workflow.findByRole("alert")).toHaveTextContent("Repository request failed with HTTP 502");
});

it("shows why GitHub cannot be read", async () => {
  const user = userEvent.setup();
  const { row } = renderWorkflow({ refinement: { repository: LINK }, tree: [409, { detail: "the GitHub App is no longer installed (11)" }] });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Change" }));
  expect(await workflow.findByRole("alert")).toHaveTextContent("the GitHub App is no longer installed (11)");
});

it("unlinks the workflow", async () => {
  const user = userEvent.setup();
  const { writes, row } = renderWorkflow({ refinement: { repository: LINK } });
  const workflow = within(await row());
  const unlink = await workflow.findByRole("button", { name: "Unlink" });
  expect(unlink).toHaveClass("bg-danger-soft", "text-danger-soft-foreground");
  expect(workflow.getByRole("button", { name: "Change" })).toHaveClass("bg-default", "text-text");
  await user.click(unlink);
  expect(await workflow.findByText("None linked.")).toBeInTheDocument();
  expect(writes).toEqual([["DELETE", `/workflows/${WORKFLOW}/repository`, null]]);
});

it("shows someone it is shared with the repository and folder, and no way to change them", async () => {
  const { row } = renderWorkflow({ refinement: { repository: { ...LINK, source_id: null } }, owner: "someone-else" });
  const workflow = within(await row());
  expect(await workflow.findByText("acme/evals · evals/web")).toBeInTheDocument();
  expect(await workflow.findByText("No runs yet.")).toBeInTheDocument();
  expect(workflow.queryByRole("button")).toBeNull();
});

it("sends a caller with no connected repository to Settings", async () => {
  const user = userEvent.setup();
  const { row } = renderWorkflow({ refinement: { repository: null }, sources: [] });
  const workflow = within(await row());
  await user.click(await workflow.findByRole("button", { name: "Link a repository" }));
  expect(await workflow.findByRole("link", { name: "Connect one in Settings" })).toHaveAttribute("href", "/settings?section=repositories");
});
