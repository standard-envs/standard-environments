// @vitest-environment node
import type { Metadata } from "next";
import { expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import * as appLayout from "./layout";
import * as rootLayout from "../layout";
import * as docsPage from "../docs/page";
import * as tasksPage from "./tasks/page";
import * as settingsPage from "./settings/page";
import * as benchmarksPage from "./benchmarks/page";
import * as communityPage from "./benchmarks/custom/page";
import * as taskSearchPage from "./benchmarks/tasks/page";
import * as benchmarkDetailPage from "./benchmarks/[id]/page";
import * as customBenchmarkPage from "./benchmarks/custom/[id]/page";
import * as analysisPage from "./benchmarks/analyses/[analysisId]/page";
import * as benchTrialPage from "./bench/[trial]/page";
import * as trialPage from "./trials/[id]/page";
import * as campaignsPage from "./campaigns/page";
import * as campaignPage from "./campaigns/[id]/page";
import * as harnessesPage from "./harnesses/page";
import * as harnessDetailPage from "./harnesses/[name]/page";
import * as harnessVersionPage from "./harnesses/versions/[versionId]/page";
import * as mcpPage from "./mcp/page";
import * as mcpDetailPage from "./mcp/[slug]/page";
import * as reviewPage from "./review/page";
import * as docsEditPage from "./docs/[slug]/edit/page";
import * as qaSourcePage from "./task-qa/[sessionId]/turns/[turnId]/sources/[sourceId]/page";
import * as taskPage from "./tasks/[id]/page";
import * as draftPage from "./tasks/drafts/[id]/page";
import * as draftComparePage from "./tasks/drafts/[id]/compare/page";
import * as evalPage from "./tasks/evals/[evalId]/page";
import * as evalLibraryTaskPage from "./tasks/eval-library/[taskId]/page";
import * as traceGroupPage from "./tasks/traces/[groupId]/page";
import * as collectedRunPage from "./tasks/refinement-sessions/[workflowId]/runs/[runId]/page";
import * as workflowPage from "./tasks/workflows/[workflowId]/page";
import * as workflowLanePage from "./tasks/workflows/[workflowId]/lanes/[lane]/page";
import * as workflowRefinePage from "./tasks/workflows/[workflowId]/refine/page";
import * as workflowRoundPage from "./tasks/workflows/[workflowId]/rounds/[roundId]/page";
import * as workflowEvalPage from "./tasks/workflows/[workflowId]/rounds/[roundId]/eval/page";
import * as workflowRunPage from "./tasks/workflows/[workflowId]/runs/[runId]/page";
import * as workflowSettingsPage from "./tasks/workflows/[workflowId]/settings/page";

type MetadataArgs = {
  readonly params?: Promise<Record<string, string>>;
  readonly searchParams?: Promise<Record<string, string | undefined>>;
};

type MetadataModule =
  | { readonly metadata?: Metadata }
  | { readonly generateMetadata: (args: never) => Metadata | Promise<Metadata> };

/** Resolve static or generated metadata title from a Next.js page module. */
async function titleOf(mod: MetadataModule, args: MetadataArgs = {}): Promise<unknown> {
  if ("generateMetadata" in mod && typeof mod.generateMetadata === "function") {
    return (await mod.generateMetadata(args as never)).title;
  }
  return "metadata" in mod ? mod.metadata?.title : undefined;
}

it("keeps the title template in (app) layout so root /docs titles are not double-suffixed", () => {
  expect(appLayout.metadata.title).toEqual({
    default: "Standard Environments",
    template: "%s — Standard Environments",
  });
  expect(rootLayout.generateMetadata().title).toBe("Standard Environments");
  expect(docsPage.generateMetadata().title).toBe("Documentation — Standard Environments");
});

it("resolves Hub and Settings page titles from their section registries", async () => {
  expect(await titleOf(tasksPage, { searchParams: Promise.resolve({}) })).toBe("My benchmarks");
  expect(await titleOf(tasksPage, { searchParams: Promise.resolve({ section: "workflows" }) })).toBe("Workflows");
  expect(await titleOf(tasksPage, { searchParams: Promise.resolve({ section: "tasks" }) })).toBe("Tasks");
  expect(await titleOf(settingsPage, { searchParams: Promise.resolve({}) })).toBe("Credentials");
  expect(await titleOf(settingsPage, { searchParams: Promise.resolve({ section: "repositories" }) })).toBe("Repositories");
});

it("defines distinct titles for all static and dynamic (app) server routes", async () => {
  const cases: [string, MetadataModule, MetadataArgs, string][] = [
    ["/benchmarks", benchmarksPage, {}, "Benchmarks"],
    ["/benchmarks/custom", communityPage, {}, "Community benchmarks"],
    ["/benchmarks/tasks", taskSearchPage, {}, "Task search"],
    ["/benchmarks/[id]", benchmarkDetailPage, { params: Promise.resolve({ id: "Acme-Bench" }) }, "acme-bench"],
    ["/benchmarks/custom/[id]", customBenchmarkPage, { params: Promise.resolve({ id: "b1" }) }, "Custom benchmark"],
    ["/benchmarks/analyses/[analysisId]", analysisPage, { params: Promise.resolve({ analysisId: "a1" }) }, "Analysis"],
    ["/bench/[trial]", benchTrialPage, { params: Promise.resolve({ trial: "t1" }) }, "Trial"],
    ["/trials/[id]", trialPage, { params: Promise.resolve({ id: "t1" }) }, "Trial"],
    ["/campaigns", campaignsPage, {}, "Campaigns"],
    ["/campaigns/[id]", campaignPage, { params: Promise.resolve({ id: "c1" }) }, "Campaign"],
    ["/harnesses", harnessesPage, {}, "Harnesses"],
    ["/harnesses/[name]", harnessDetailPage, { params: Promise.resolve({ name: "codex" }) }, "codex"],
    ["/harnesses/versions/[versionId]", harnessVersionPage, { params: Promise.resolve({ versionId: "v1" }) }, "Harness version"],
    ["/mcp", mcpPage, {}, "MCP servers"],
    ["/mcp/[slug]", mcpDetailPage, { params: Promise.resolve({ slug: "github" }) }, "github"],
    ["/review", reviewPage, {}, "Review queue"],
    ["/docs/[slug]/edit", docsEditPage, { params: Promise.resolve({ slug: "setup" }) }, "Edit documentation"],
    ["/task-qa source", qaSourcePage, { params: Promise.resolve({ sessionId: "s", turnId: "t", sourceId: "x" }) }, "Conversation source"],
    ["/tasks/[id]", taskPage, { params: Promise.resolve({ id: "t1" }) }, "Task"],
    ["/tasks/drafts/[id]", draftPage, { params: Promise.resolve({ id: "d1" }) }, "Task draft"],
    ["/tasks/drafts/[id]/compare", draftComparePage, { params: Promise.resolve({ id: "d1" }) }, "Compare draft"],
    ["/tasks/evals/[evalId]", evalPage, { params: Promise.resolve({ evalId: "e1" }) }, "Eval"],
    ["/tasks/eval-library/[taskId]", evalLibraryTaskPage, { params: Promise.resolve({ taskId: "t1" }) }, "Eval library task"],
    ["/tasks/traces/[groupId]", traceGroupPage, { params: Promise.resolve({ groupId: "g1" }) }, "Trace group"],
    ["/tasks/refinement-sessions/.../runs/[runId]", collectedRunPage, { params: Promise.resolve({ workflowId: "w1", runId: "r1" }) }, "Collected run"],
    ["/tasks/workflows/[workflowId]", workflowPage, { params: Promise.resolve({ workflowId: "w1" }), searchParams: Promise.resolve({}) }, "Workflow"],
    ["/tasks/workflows/[workflowId]?view=log", workflowPage, { params: Promise.resolve({ workflowId: "w1" }), searchParams: Promise.resolve({ view: "log" }) }, "Workflow log"],
    ["/tasks/workflows/[workflowId]/lanes/[lane]", workflowLanePage, { params: Promise.resolve({ workflowId: "w1", lane: "main" }) }, "Workflow lane"],
    ["/tasks/workflows/[workflowId]/refine", workflowRefinePage, { params: Promise.resolve({ workflowId: "w1" }) }, "Refine workflow"],
    ["/tasks/workflows/[workflowId]/rounds/[roundId]", workflowRoundPage, { params: Promise.resolve({ workflowId: "w1", roundId: "r1" }) }, "Round plan"],
    ["/tasks/workflows/[workflowId]/rounds/[roundId]/eval", workflowEvalPage, { params: Promise.resolve({ workflowId: "w1", roundId: "r1" }) }, "Round eval"],
    ["/tasks/workflows/[workflowId]/runs/[runId]", workflowRunPage, { params: Promise.resolve({ workflowId: "w1", runId: "r1" }) }, "Workflow run"],
    ["/tasks/workflows/[workflowId]/settings", workflowSettingsPage, { params: Promise.resolve({ workflowId: "w1" }) }, "Workflow settings"],
  ];

  for (const [label, mod, args, expected] of cases) {
    expect(await titleOf(mod, args), label).toBe(expected);
  }
});
