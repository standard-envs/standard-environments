import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { WorkflowLaneView } from "@/app/(app)/tasks/workflows/[workflowId]/lanes/[lane]/lane-page";
import { RefineFormView } from "@/app/(app)/tasks/workflows/[workflowId]/refine/refine-form";
import { WorkflowSettingsView } from "@/app/(app)/tasks/workflows/[workflowId]/settings/workflow-settings";
import { WorkflowPageView } from "@/app/(app)/tasks/workflows/[workflowId]/workflow-page";
import { AgentTraces } from "@/components/agent-traces";
import { LoopSettingsCard } from "@/components/loop-settings";
import { WorkflowRepository } from "@/components/workflow-repository";
import * as analysesApi from "@/data/analyses-client";
import { refinementKeys } from "@/data/refinement-client";
import {
  repositoryForLane,
  traceKeys,
  type LinkedRepository,
  type TraceFolderDetail,
} from "@/data/traces-client";
import { API_BASE_URL } from "@/lib/api-base";
import { announceAccountChange } from "@/lib/early-mint";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { LiveEventsProvider } from "@/lib/live-events";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";
import { ViewerQueryClient } from "@/lib/viewer-cache";
import { keyRefusal } from "@/lib/zero-revocation-gate";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

const OWNER = identityStore.PRESETS.contributor.userId;
const SHARED = "shared-viewer-1";
const WORKFLOW = "f0000000-0000-4000-8000-000000000039";
const WORKFLOW_2 = "f0000000-0000-4000-8000-000000000040";
const [WF_SRC, ALPHA_SRC, BETA_SRC] = [
  "50000000-0000-4000-8000-000000000101",
  "50000000-0000-4000-8000-000000000102",
  "50000000-0000-4000-8000-000000000103",
];

const WF_LINK: LinkedRepository = {
  full_name: "acme/wf",
  folder: "skills",
  linked_at: "2026-12-26T00:00:00Z",
  source_id: WF_SRC,
};
const ALPHA_LINK: LinkedRepository = {
  full_name: "acme/wf",
  folder: "packages/a/skills",
  linked_at: "2026-12-26T01:00:00Z",
  source_id: WF_SRC,
};
const BETA_LINK: LinkedRepository = {
  full_name: "acme/wf",
  folder: "packages/b/skills",
  linked_at: "2026-12-26T02:00:00Z",
  source_id: WF_SRC,
};
const ALPHA_OWN_LINK: LinkedRepository = {
  full_name: "acme/alpha",
  folder: "skills",
  linked_at: "2026-12-26T01:00:00Z",
  source_id: ALPHA_SRC,
};
const BETA_OWN_LINK: LinkedRepository = {
  full_name: "acme/beta",
  folder: "",
  linked_at: "2026-12-26T02:00:00Z",
  source_id: BETA_SRC,
};

/** One connected repository row returned by `GET /repo-sources`. */
function sourceRow(sourceId: string, fullName: string, repoId: number) {
  return {
    source_id: sourceId,
    installation_id: 11,
    github_repo_id: repoId,
    full_name: fullName,
    default_branch: "main",
    manifest_path: "se.toml",
    created_at: "2026-12-01T10:00:00Z",
    benchmarks: [],
  };
}

const DEFAULT_SOURCES = [
  sourceRow(WF_SRC, "acme/wf", 201),
  sourceRow(ALPHA_SRC, "acme/alpha", 202),
  sourceRow(BETA_SRC, "acme/beta", 203),
];

const OVERLAPPING_TREE = {
  commit: "a".repeat(40),
  truncated: false,
  paths: [
    "README.md",
    "skills/run.md",
    "packages/a/skills/run.md",
    "packages/b/skills/run.md",
  ],
  sizes: {
    "README.md": 10,
    "skills/run.md": 20,
    "packages/a/skills/run.md": 30,
    "packages/b/skills/run.md": 40,
  },
};

const REPO_REASON = { code: "repository", summary: "The linked repository can't be reached." };

/** One ended workflow run fixture for *lane*. */
function runRow(lane: string, runId: string, folder = "run-1", name = "nightly") {
  return {
    run_id: runId,
    workflow_id: WORKFLOW,
    lane,
    folder,
    name,
    source_url: null,
    started_at: "2026-12-25T10:00:00Z",
    last_event_at: "2026-12-25T11:00:00Z",
    ended_at: "2026-12-25T11:00:00Z",
    session_count: 1,
    step_count: 4,
    total_tokens: 100,
    estimated_cost_usd: 0.01,
  };
}

/** Minimal settings document matching production `settingsSchema` for workflow and optional *lane*. */
function settingsDoc(lane?: string, owner = true, workflowId = WORKFLOW) {
  const target = (scope: string | null) => ({
    name: "target",
    lane: scope,
    type: "label",
    label: "Target",
    value: "not set",
    choices: null,
    set: false,
    inherited_from: "default",
    help: "",
    withheld: null,
  });
  const stopAt = (scope: string | null) => ({
    name: "stop_at",
    lane: scope,
    type: "choice",
    label: "Stop at",
    value: "plan",
    choices: [
      { value: "plan", label: "The plan, for you to review" },
      { value: "pr", label: "Open the PR" },
    ],
    set: scope === null,
    inherited_from: scope === null ? "default" : "workflow",
    help: "",
    withheld: null,
  });
  const cli = (scope: string | null) => ({
    name: "cli",
    lane: scope,
    type: "choice",
    label: "Agent CLI",
    value: "codex",
    choices: [
      {
        value: "codex",
        label: "Codex",
        models: [{ value: "gpt-6.2-sol", label: "gpt-6.2-sol", efforts: ["medium", "high"] }],
      },
    ],
    set: scope === null,
    inherited_from: scope === null ? "default" : "workflow",
    help: "",
    withheld: null,
  });
  const rows = (scope: string | null) => [target(scope), stopAt(scope), cli(scope)];
  return {
    workflow: workflowId,
    owner,
    settings: lane ? [...rows(null), ...rows(lane)] : rows(null),
    setting_texts: [],
    setting_defaults: [],
  };
}

/** One workflow folder wire payload with exact workflow and lane links. */
function folderWire({
  workflowId = WORKFLOW,
  name = "Rex",
  owner = OWNER,
  repository = WF_LINK as LinkedRepository | null,
  laneRepositories = {} as Record<string, LinkedRepository>,
}: {
  workflowId?: string;
  name?: string;
  owner?: string;
  repository?: LinkedRepository | null;
  laneRepositories?: Record<string, LinkedRepository>;
} = {}) {
  return {
    folder_id: workflowId,
    owner_id: owner,
    name,
    created_at: "2026-12-01T00:00:00Z",
    groups: [],
    refinement: {
      repository,
      lane_repositories: laneRepositories,
    },
  };
}

/** One parsed `TraceFolderDetail` matching `fetchTraceFolder`. */
function folderDetail({
  workflowId = WORKFLOW,
  name = "Rex",
  owner = OWNER,
  repository = WF_LINK as LinkedRepository | null,
  laneRepositories = {} as Record<string, LinkedRepository>,
}: {
  workflowId?: string;
  name?: string;
  owner?: string;
  repository?: LinkedRepository | null;
  laneRepositories?: Record<string, LinkedRepository>;
} = {}): TraceFolderDetail {
  return {
    folder_id: workflowId,
    owner_id: owner,
    name,
    created_at: "2026-12-01T00:00:00Z",
    groups: [],
    refinement: {
      repository,
      lane_repositories: new Map(Object.entries(laneRepositories)),
    },
  };
}

/** Full workflow refinement document with repository waiting reasons. */
function recordsDoc({
  owner = true,
  lanes = ["lane-own", "lane-same-base", "lane-unlinked"],
}: {
  owner?: boolean;
  lanes?: readonly string[];
} = {}) {
  return {
    format: 1,
    workflows: [
      {
        id: WORKFLOW,
        name: "Rex",
        status: "idle",
        own: owner,
        problem: null,
        lanes: lanes.length,
        lanes_on: lanes.length,
        runs: lanes.length,
        open: lanes.length,
        master_due: false,
        hide_off: false,
        group: null,
        actions: [],
      },
    ],
    lanes: lanes.map((name) => ({
      workflow: WORKFLOW,
      name,
      on: true,
      grouping: "off",
      status: "waiting",
      runs: 1,
      open: 1,
      next_run: "run-1",
      latest: null,
      waiting: REPO_REASON,
      actions: [],
    })),
    runs: lanes.map((name) => ({
      workflow: WORKFLOW,
      lane: name,
      name: "run-1",
      started_at: "2026-12-25T10:00:00Z",
      saved_at: "2026-12-25T11:00:00Z",
      finished: true,
      trace_files: 1,
      refined: false,
      refined_by: null,
      refined_at: null,
      importing_since: null,
      waiting: REPO_REASON,
      outcomes: null,
      board: null,
      rounds: [],
      round: null,
      actions: [],
    })),
    rounds: [],
  };
}

/** Expand a collapsed Loop settings `<details>` disclosure if closed. */
function ensureExpanded(section: HTMLElement) {
  const details = section.querySelector("details");
  if (details && !details.hasAttribute("open")) {
    const summary = details.querySelector("summary");
    if (summary) summary.click();
  }
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  sessionStorage.clear();
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "workflow-refinement",
    version: "1",
    targets: [],
    refusal: null,
  });
});

afterEach(() => {
  cleanup();
  announceAccountChange("test-cleanup");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([401, 403, 404] as const)(
  "keeps mounted embedded %i write refusal latched across repeated 503s, multiple remounts, manual patches, and partial recovery until both folder and settings succeed",
  async (status) => {
    const user = userEvent.setup();
    let folderStatus = 200;
    let settingsStatus = 200;
    let laneLinks: Record<string, LinkedRepository> = { alpha: ALPHA_OWN_LINK };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
        const path = String(input).slice(API_BASE_URL.length);
        if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
          return Response.json(
            { detail: status === 404 ? "Workflow not found" : "Denied" },
            { status },
          );
        }
        if (path === `/trace-folders/${WORKFLOW}`) {
          if (folderStatus !== 200) return Response.json({ detail: "Unavailable" }, { status: folderStatus });
          return Response.json(folderWire({ laneRepositories: laneLinks }));
        }
        if (path.startsWith(`/refinement/workflows/${WORKFLOW}/settings`)) {
          const lane = new URL(`http://local${path}`).searchParams.get("lane") ?? undefined;
          if (lane === "alpha" && settingsStatus !== 200) {
            return Response.json({ detail: "Unavailable" }, { status: settingsStatus });
          }
          return Response.json(settingsDoc(lane));
        }
        if (path === `/refinement/workflows/${WORKFLOW}/database`) return Response.json({ connections: [], is_set: false });
        if (path.startsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) {
          return Response.json({ clis: [], choices: [], picks: [] });
        }
        return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
      }),
    );

    const { Wrapper, client } = liveWrapper();
    const view = render(<WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" />, { wrapper: Wrapper });

    const section = await screen.findByRole("region", { name: "Loop settings for alpha" });
    ensureExpanded(section);
    expect(within(section).getByText("acme/alpha · skills")).toBeInTheDocument();

    folderStatus = 503;
    settingsStatus = 503;
    await user.click(within(section).getByRole("button", { name: "Unlink" }));

    const workflowMsg = status === 404 ? "This workflow was not found." : "You don't have access to this workflow.";
    expect(await screen.findByText(workflowMsg)).toBeInTheDocument();
    expect(screen.queryByText("acme/alpha · skills")).toBeNull();
    expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();

    // Manual cache patch must not unmask either key.
    act(() => {
      client.setQueryData(traceKeys.folder(OWNER, WORKFLOW), folderDetail({ laneRepositories: laneLinks }));
    });
    expect(screen.queryByText("acme/alpha · skills")).toBeNull();

    // Unmount and remount TWICE while both endpoints return 503.
    for (let mount = 1; mount <= 2; mount += 1) {
      view.rerender(<div />);
      view.rerender(<WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" />);
      expect(await screen.findByText("Could not load this workflow.")).toBeInTheDocument();
      expect(screen.queryByText("acme/alpha · skills")).toBeNull();
      expect(screen.queryByRole("button", { name: "Change" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();
    }

    // Unrelated lane beta settings read succeeding must not lift alpha's settings refusal.
    await client.fetchQuery({
      queryKey: [...refinementKeys.settings(OWNER, WORKFLOW), "beta"],
      queryFn: async () => settingsDoc("beta"),
    });
    expect(keyRefusal(client, [...refinementKeys.settings(OWNER, WORKFLOW), "alpha"])).toBeDefined();

    // Partial recovery 1: folder 200 while alpha settings still 503 -> card stays refused, Target & controls hidden.
    folderStatus = 200;
    laneLinks = { alpha: BETA_OWN_LINK };
    view.rerender(<div />);
    view.rerender(<WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" />);
    const settingsMsg = status === 404 ? "Loop settings were not found." : "You don't have access to these settings.";
    expect(await screen.findByText(settingsMsg)).toBeInTheDocument();
    expect(screen.queryByText("acme/alpha · skills")).toBeNull();
    expect(screen.queryByText("acme/beta · whole repository")).toBeNull();
    expect(screen.queryByRole("button", { name: "Change" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();

    // Full recovery: both folder and alpha settings return 200 -> controls and updated link reappear.
    settingsStatus = 200;
    view.rerender(<div />);
    view.rerender(<WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" />);
    const restored = await screen.findByRole("region", { name: "Loop settings for alpha" });
    ensureExpanded(restored);
    expect(await within(restored).findByText("acme/beta · whole repository")).toBeInTheDocument();
    expect(within(restored).getByRole("button", { name: "Change" })).toBeInTheDocument();
  },
);

it("keeps direct LoopSettingsCard refused during reverse partial recovery (settings 200 while folder stays 503) and recovers only after folder 200", async () => {
  const user = userEvent.setup();
  let folderStatus = 503;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        return Response.json({ detail: "Denied" }, { status: 403 });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        if (folderStatus !== 200) return Response.json({ detail: "Unavailable" }, { status: folderStatus });
        return Response.json(folderWire({ laneRepositories: { alpha: ALPHA_OWN_LINK } }));
      }
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/settings`)) {
        return Response.json(settingsDoc("alpha"));
      }
      if (path === `/refinement/workflows/${WORKFLOW}/database`) return Response.json({ connections: [], is_set: false });
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) {
        return Response.json({ clis: [], choices: [], picks: [] });
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const { Wrapper, client } = liveWrapper();
  const folderProp = folderDetail({ laneRepositories: { alpha: ALPHA_OWN_LINK } });
  const view = render(<LoopSettingsCard folder={folderProp} userId={OWNER} lane="alpha" />, { wrapper: Wrapper });

  const section = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(section);
  await user.click(within(section).getByRole("button", { name: "Unlink" }));
  expect(await screen.findByText("You don't have access to these settings.")).toBeInTheDocument();

  // Settings recovers 200 on remount while folder read returns 503 -> card MUST stay refused!
  await client
    .fetchQuery({
      queryKey: traceKeys.folder(OWNER, WORKFLOW),
      staleTime: 0,
      queryFn: async () => {
        const res = await fetch(`${API_BASE_URL}/trace-folders/${WORKFLOW}`);
        if (!res.ok) throw Object.assign(new Error("Unavailable"), { status: res.status });
        return res.json();
      },
    })
    .catch(() => undefined);

  view.rerender(<div />);
  view.rerender(<LoopSettingsCard folder={folderProp} userId={OWNER} lane="alpha" />);
  await waitFor(() => expect(keyRefusal(client, [...refinementKeys.settings(OWNER, WORKFLOW), "alpha"])).toBeUndefined());
  expect(await screen.findByText("You don't have access to this workflow.")).toBeInTheDocument();
  expect(screen.queryByText("acme/alpha · skills")).toBeNull();
  expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();

  // Real folder 200 clears the folder refusal and restores the card.
  folderStatus = 200;
  await act(async () => {
    await client.fetchQuery({
      queryKey: traceKeys.folder(OWNER, WORKFLOW),
      staleTime: 0,
      queryFn: async () => (await fetch(`${API_BASE_URL}/trace-folders/${WORKFLOW}`)).json(),
    });
  });
  const restored = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(restored);
  expect(within(restored).getByText("acme/alpha · skills")).toBeInTheDocument();
});

it("explains inheritance on the owner workflow control", () => {
  const client = createQueryClient();
  const Wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const note = "Lanes use this repository and folder unless they have an override.";
  const view = render(
    <div>
      <div data-testid="workflow"><WorkflowRepository workflowId={WORKFLOW} userId={OWNER} repository={WF_LINK} owned /></div>
      <div data-testid="shared"><WorkflowRepository workflowId={WORKFLOW} userId={SHARED} repository={WF_LINK} owned={false} /></div>
      <div data-testid="lane"><WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned /></div>
    </div>,
    { wrapper: Wrapper },
  );
  expect(within(screen.getByTestId("workflow")).getByText(note)).toBeInTheDocument();
  expect(within(screen.getByTestId("lane")).queryByText(note)).not.toBeInTheDocument();
  expect(within(screen.getByTestId("shared")).queryByText(note)).not.toBeInTheDocument();
  view.unmount();
});

it("keeps standalone WorkflowRepository refused across multiple remounts, repeated 503s, and simultaneous mounts until real folder 200", async () => {
  const user = userEvent.setup();
  let folderStatus = 503;
  let folder503Count = 0;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        return Response.json({ detail: "Denied" }, { status: 403 });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        if (folderStatus !== 200) {
          folder503Count += 1;
          return Response.json({ detail: "Unavailable" }, { status: folderStatus });
        }
        return Response.json(folderWire({ laneRepositories: { alpha: ALPHA_OWN_LINK } }));
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const client = createQueryClient();
  const Wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const view = render(
    <div>
      <div data-testid="mount-a">
        <WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned />
      </div>
      <div data-testid="mount-b">
        <WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned />
      </div>
    </div>,
    { wrapper: Wrapper },
  );

  await user.click(within(screen.getByTestId("mount-a")).getByRole("button", { name: "Unlink" }));
  await waitFor(() => {
    expect(within(screen.getByTestId("mount-a")).getByText("You don't have access to this workflow.")).toBeInTheDocument();
    expect(within(screen.getByTestId("mount-b")).getByText("You don't have access to this workflow.")).toBeInTheDocument();
  });
  expect(screen.queryByText("acme/alpha · skills")).toBeNull();

  // Manual cache write and two real mocked 503 refetches across two remounts must stay refused.
  act(() => {
    client.setQueryData(traceKeys.folder(OWNER, WORKFLOW), folderDetail({ laneRepositories: { alpha: ALPHA_OWN_LINK } }));
  });
  for (let i = 0; i < 2; i += 1) {
    const failed = await client
      .fetchQuery({
        queryKey: traceKeys.folder(OWNER, WORKFLOW),
        staleTime: 0,
        retry: false,
        queryFn: async () => {
          const res = await fetch(`${API_BASE_URL}/trace-folders/${WORKFLOW}`);
          if (!res.ok) throw Object.assign(new Error("Unavailable"), { status: res.status });
          return res.json();
        },
      })
      .then(() => null)
      .catch((err: unknown) => err);
    expect(failed).toMatchObject({ status: 503 });
    expect(folder503Count).toBe(i + 1);
    view.rerender(<div />);
    view.rerender(<WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned />);
    expect(await screen.findByText("You don't have access to this workflow.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();
  }

  // Real folder 200 restores standalone WorkflowRepository.
  folderStatus = 200;
  await act(async () => {
    await client.fetchQuery({
      queryKey: traceKeys.folder(OWNER, WORKFLOW),
      staleTime: 0,
      queryFn: async () => (await fetch(`${API_BASE_URL}/trace-folders/${WORKFLOW}`)).json(),
    });
  });
  expect(await screen.findByText("acme/alpha · skills")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Unlink" })).toBeInTheDocument();
});

it("persists a retired-client 403 delivered across an unmount-to-remount gap through a second remount and repeated 503s", async () => {
  const user = userEvent.setup();
  let releaseDelete!: (res: Response) => void;
  let folderStatus = 200;
  let folder503Count = 0;
  let settingsStatus = 200;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        return new Promise<Response>((resolve) => {
          releaseDelete = resolve;
        });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        if (folderStatus !== 200) {
          folder503Count += 1;
          return Response.json({ detail: "Unavailable" }, { status: folderStatus });
        }
        return Response.json(folderWire({ laneRepositories: { alpha: ALPHA_OWN_LINK } }));
      }
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/settings`)) {
        if (settingsStatus !== 200) return Response.json({ detail: "Unavailable" }, { status: settingsStatus });
        return Response.json(settingsDoc("alpha"));
      }
      if (path === `/refinement/workflows/${WORKFLOW}/database`) return Response.json({ connections: [], is_set: false });
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) {
        return Response.json({ clis: [], choices: [], picks: [] });
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  /** Keep production retry count on the test client while removing the 1s backoff delay for this folder query. */
  function ZeroFolderRetryDelay() {
    const client = useQueryClient();
    client.setQueryDefaults(traceKeys.folder(OWNER, WORKFLOW), { retryDelay: 0 });
    return null;
  }

  const tree = (role: "contributor" | "admin", mounted: boolean) => (
    <IdentityProvider initialIdentity={{ userId: OWNER, displayName: "Owner", role, canReview: role === "admin" }}>
      <ViewerQueryClient>
        <ZeroFolderRetryDelay />
        <LiveEventsProvider>
          {mounted ? <WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" /> : <div data-testid="away" />}
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree("contributor", true));
  const section = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(section);
  await user.click(within(section).getByRole("button", { name: "Unlink" }));
  await waitFor(() => expect(releaseDelete).toBeDefined());

  // Retire client1 (role switch -> new ViewerQueryClient) while leaving view unmounted during the 403 reply.
  view.rerender(tree("admin", false));
  await act(async () => {
    releaseDelete(Response.json({ detail: "Denied" }, { status: 403 }));
    await Promise.resolve();
  });

  // Remount 1 on client2 receives delivery and persists refusal in client2's zero-revocation-gate.
  view.rerender(tree("admin", true));
  expect(await screen.findByText("You don't have access to this workflow.")).toBeInTheDocument();
  expect(screen.queryByText("acme/alpha · skills")).toBeNull();

  // Remount 2 on the same client2 while both GETs return 503 MUST stay refused even after pendingOutcome was consumed!
  folderStatus = 503;
  settingsStatus = 503;
  view.rerender(tree("admin", false));
  view.rerender(tree("admin", true));
  expect(await screen.findByText("Could not load this workflow.")).toBeInTheDocument();
  expect(folder503Count).toBe(2);
  expect(screen.queryByText("acme/alpha · skills")).toBeNull();
  expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();
});

it("guards L1 AgentTraces summary and refinement subscription behind folder refusal across write 403 and manual cache patch", async () => {
  const user = userEvent.setup();
  let folderStatus = 200;
  let refinementCalls = 0;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository`) {
        return Response.json({ detail: "Denied" }, { status: 403 });
      }
      if (path === "/trace-folders") {
        return Response.json([
          { folder_id: WORKFLOW, owner_id: OWNER, name: "Rex", created_at: "2026-12-01T00:00:00Z" },
        ]);
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        if (folderStatus !== 200) return Response.json({ detail: "Unavailable" }, { status: folderStatus });
        return Response.json(folderWire({ repository: WF_LINK }));
      }
      if (path === `/workflows/${WORKFLOW}/lanes`) return Response.json({ lanes: [] });
      if (path === "/refinement/workflows" || path === `/refinement/workflows/${WORKFLOW}`) {
        refinementCalls += 1;
        return Response.json(recordsDoc());
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const { Wrapper, client } = liveWrapper();
  render(<AgentTraces />, { wrapper: Wrapper });

  const row = await screen.findByRole("listitem", { name: "Rex" });
  expect(await within(row).findByText("acme/wf · skills")).toBeInTheDocument();
  expect(await within(row).findByText("No runs yet.")).toBeInTheDocument();
  const callsBeforeRefusal = refinementCalls;

  folderStatus = 503;
  await user.click(within(row).getByRole("button", { name: "Unlink" }));
  await waitFor(() => expect(within(row).queryByText("acme/wf · skills")).toBeNull());
  expect(within(row).queryByText(/Loading lanes|No runs yet\./)).toBeNull();

  // Manual cache patch must not unmask L1 summary, repository, or restart refinement subscription.
  await act(async () => {
    client.setQueryData(traceKeys.folder(OWNER, WORKFLOW), folderDetail({ repository: WF_LINK }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(within(row).queryByText("acme/wf · skills")).toBeNull();
  expect(within(row).queryByText(/Loading lanes|No runs yet\./)).toBeNull();
  expect(refinementCalls).toBe(callsBeforeRefusal);
});

it.each([403, 404] as const)(
  "keeps L1 TraceFolderRow %i access refusal intact when a later folder refetch fails with transient 503",
  async (denialStatus) => {
    const user = userEvent.setup();
    let folderStatus = 200;
    let folder503Count = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
        const path = String(input).slice(API_BASE_URL.length);
        if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository`) {
          return Response.json(
            { detail: denialStatus === 404 ? "Workflow not found" : "Denied" },
            { status: denialStatus },
          );
        }
        if (path === "/trace-folders") {
          return Response.json([
            { folder_id: WORKFLOW, owner_id: OWNER, name: "Rex", created_at: "2026-12-01T00:00:00Z" },
          ]);
        }
        if (path === `/trace-folders/${WORKFLOW}`) {
          if (folderStatus !== 200) {
            folder503Count += 1;
            return Response.json({ detail: "Unavailable" }, { status: folderStatus });
          }
          return Response.json(folderWire({ repository: WF_LINK }));
        }
        if (path === `/workflows/${WORKFLOW}/lanes`) return Response.json({ lanes: [] });
        if (path === "/refinement/workflows" || path === `/refinement/workflows/${WORKFLOW}`) {
          return Response.json(recordsDoc());
        }
        if (path === "/settings/plugins/mine") return Response.json({ picks: [] });
        return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
      }),
    );

    const { Wrapper, client } = liveWrapper();
    render(<AgentTraces />, { wrapper: Wrapper });

    const row = await screen.findByRole("listitem", { name: "Rex" });
    expect(await within(row).findByText("acme/wf · skills")).toBeInTheDocument();

    folderStatus = 503;
    await user.click(within(row).getByRole("button", { name: "Unlink" }));
    if (denialStatus === 404) {
      await waitFor(() => expect(screen.queryByRole("listitem", { name: "Rex" })).toBeNull());
    } else {
      expect(await within(row).findByText("You don't have access to this workflow.")).toBeInTheDocument();
    }

    // Trigger a transient 503 refetch while the access refusal is latched and flush notifyManager into React.
    await act(async () => {
      await client.refetchQueries({ queryKey: traceKeys.folder(OWNER, WORKFLOW), exact: true });
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(folder503Count).toBe(1);
    expect(client.getQueryState(traceKeys.folder(OWNER, WORKFLOW))?.error).toMatchObject({ status: 503 });
    expect(screen.queryByText("Could not load this workflow.")).toBeNull();
    if (denialStatus === 404) {
      expect(screen.queryByRole("listitem", { name: "Rex" })).toBeNull();
    } else {
      expect(within(row).getByText("You don't have access to this workflow.")).toBeInTheDocument();
      expect(within(row).queryByRole("button", { name: "Retry" })).toBeNull();
    }
  },
);

it("distinguishes PUT Workflow not found 404 from missing-source 404, keeps tree 409 and lane 422 inline, and accepts a valid runless lane", async () => {
  const user = userEvent.setup();
  let putMode: "missing-source" | "invalid-lane" | "ok" | "workflow-404" = "missing-source";
  let tree409 = true;
  let laneLinks: Record<string, LinkedRepository> = {};
  const putPaths: string[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "PUT" && path.startsWith(`/workflows/${WORKFLOW}/repository`)) {
        putPaths.push(path);
        if (putMode === "missing-source") {
          return Response.json({ detail: `no repository source ${ALPHA_SRC}` }, { status: 404 });
        }
        if (putMode === "invalid-lane") {
          return Response.json(
            { detail: [{ msg: "Value error, lane must be one folder name, not a path" }] },
            { status: 422 },
          );
        }
        if (putMode === "workflow-404") {
          return Response.json({ detail: "Workflow not found" }, { status: 404 });
        }
        laneLinks = { "runless-lane": ALPHA_OWN_LINK };
        return Response.json(ALPHA_OWN_LINK);
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        return Response.json(folderWire({ repository: null, laneRepositories: laneLinks }));
      }
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/settings`)) {
        return Response.json(settingsDoc("runless-lane"));
      }
      if (path === `/refinement/workflows/${WORKFLOW}/database`) return Response.json({ connections: [], is_set: false });
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) {
        return Response.json({ clis: [], choices: [], picks: [] });
      }
      if (path === "/repo-sources") return Response.json(DEFAULT_SOURCES);
      if (path === `/repo-sources/${ALPHA_SRC}/tree`) {
        if (tree409) {
          return Response.json({ detail: "the GitHub App is no longer installed (11)" }, { status: 409 });
        }
        return Response.json(OVERLAPPING_TREE);
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const { Wrapper, client } = liveWrapper();
  render(<WorkflowSettingsView workflowId={WORKFLOW} lane="runless-lane" />, { wrapper: Wrapper });

  const section = await screen.findByRole("region", { name: "Loop settings for runless-lane" });
  expect(within(section).getByText("None linked for this lane.")).toBeInTheDocument();
  await user.click(within(section).getByRole("button", { name: "Link a repository" }));
  await user.selectOptions(await within(section).findByLabelText("Connected repository"), ALPHA_SRC);

  // 1. Tree 409 stays inline without refusing workflow access.
  expect(await within(section).findByText("the GitHub App is no longer installed (11)")).toBeInTheDocument();
  expect(keyRefusal(client, traceKeys.folder(OWNER, WORKFLOW))).toBeUndefined();

  // 2. PUT missing-source 404 via real requestErrorDetail stays inline without refusing workflow access.
  await user.click(within(section).getByRole("button", { name: "Use the whole repository" }));
  expect(await within(section).findByText(`no repository source ${ALPHA_SRC}`)).toBeInTheDocument();
  expect(keyRefusal(client, traceKeys.folder(OWNER, WORKFLOW))).toBeUndefined();
  expect(keyRefusal(client, [...refinementKeys.settings(OWNER, WORKFLOW), "runless-lane"])).toBeUndefined();

  // 3. PUT 422 stays inline without refusing workflow access.
  putMode = "invalid-lane";
  await user.click(within(section).getByRole("button", { name: "Use the whole repository" }));
  expect(await within(section).findByText(/lane must be one folder name, not a path/)).toBeInTheDocument();
  expect(keyRefusal(client, traceKeys.folder(OWNER, WORKFLOW))).toBeUndefined();

  // 4. Valid runless lane succeeds (200) and displays linked repository.
  tree409 = false;
  putMode = "ok";
  await user.click(within(section).getByRole("button", { name: "Use the whole repository" }));
  expect(await within(section).findByText("acme/alpha · skills")).toBeInTheDocument();
  expect(putPaths.at(-1)).toBe(`/workflows/${WORKFLOW}/repository?lane=runless-lane`);

  // 5. PUT "Workflow not found" 404 via real requestErrorDetail triggers durable workflow refusal.
  putMode = "workflow-404";
  await user.click(within(section).getByRole("button", { name: "Change" }));
  await user.click(await within(section).findByRole("button", { name: "Use the whole repository" }));
  expect(await screen.findByText("This workflow was not found.")).toBeInTheDocument();
  expect(keyRefusal(client, traceKeys.folder(OWNER, WORKFLOW))).toBeDefined();
  expect(keyRefusal(client, [...refinementKeys.settings(OWNER, WORKFLOW), "runless-lane"])).toBeDefined();
});

it("drops a disconnected source both from a non-empty list and when the list becomes empty without querying its tree", async () => {
  const user = userEvent.setup();
  let sources = [sourceRow(ALPHA_SRC, "acme/alpha", 202), sourceRow(BETA_SRC, "acme/beta", 203)];
  const treeFetches: string[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (path === "/repo-sources") return Response.json(sources);
      if (path.endsWith("/tree")) {
        treeFetches.push(path);
        return Response.json(OVERLAPPING_TREE);
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const client = createQueryClient();
  const Wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(<WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned embedded />, {
    wrapper: Wrapper,
  });

  // Case A: ALPHA_SRC removed while BETA_SRC remains.
  sources = [sourceRow(BETA_SRC, "acme/beta", 203)];
  await user.click(screen.getByRole("button", { name: "Change" }));
  const select = await screen.findByLabelText("Connected repository");
  await waitFor(() => expect(select).toHaveValue(""));
  expect(screen.getByRole("button", { name: "Use the whole repository" })).toBeDisabled();

  // Case B: all connected sources removed -> empty list [], no new tree query for ALPHA_SRC, Settings link shown.
  const fetchesBeforeEmpty = treeFetches.filter((p) => p.includes(ALPHA_SRC)).length;
  sources = [];
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["repo-sources"] });
  });
  expect(await screen.findByText(/You have no connected repositories\./)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Connect one in Settings" })).toHaveAttribute(
    "href",
    "/settings?section=repositories",
  );
  expect(treeFetches.filter((p) => p.includes(ALPHA_SRC)).length).toBe(fetchesBeforeEmpty);
});

it("handles overlapping subfolder choices, independent clearing, PARITY-TARGET views, and owner vs shared role isolation", async () => {
  const user = userEvent.setup();
  let wfLink: LinkedRepository | null = WF_LINK;
  const laneLinks: Record<string, LinkedRepository> = {
    "lane-own": ALPHA_LINK,
    "lane-same-base": BETA_LINK,
  };
  let viewerOwner = true;
  const writes: [string, string][] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path.startsWith(`/workflows/${WORKFLOW}/repository`)) {
        writes.push(["DELETE", path]);
        const lane = new URL(`http://local${path}`).searchParams.get("lane");
        if (lane) delete laneLinks[lane];
        else wfLink = null;
        return new Response(null, { status: 204 });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        const stripSource = (link: LinkedRepository | null) =>
          link ? (viewerOwner ? link : { ...link, source_id: null }) : null;
        return Response.json(
          folderWire({
            owner: viewerOwner ? OWNER : "someone-else",
            repository: stripSource(wfLink),
            laneRepositories: Object.fromEntries(
              Object.entries(laneLinks).map(([k, v]) => [k, stripSource(v)!]),
            ),
          }),
        );
      }
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/settings`)) {
        const lane = new URL(`http://local${path}`).searchParams.get("lane") ?? undefined;
        return Response.json(settingsDoc(lane, viewerOwner));
      }
      if (path === `/refinement/workflows/${WORKFLOW}/database`) return Response.json({ connections: [], is_set: false });
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) {
        return Response.json({ clis: [], choices: [], picks: [] });
      }
      if (path === `/refinement/workflows/${WORKFLOW}`) return Response.json(recordsDoc({ owner: viewerOwner }));
      if (path === `/refinement/workflows/${WORKFLOW}/refinements`) return Response.json({ rows: [], earlier: 0 });
      if (path === `/workflows/${WORKFLOW}/lanes`) {
        return Response.json({
          lanes: [
            { name: "lane-own", runs: 1, newest: runRow("lane-own", "r-a", "run-a", "run-a"), has_open_run: false },
            { name: "lane-same-base", runs: 1, newest: runRow("lane-same-base", "r-b", "run-b", "run-b"), has_open_run: false },
            { name: "lane-unlinked", runs: 1, newest: runRow("lane-unlinked", "r-u", "run-u", "run-u"), has_open_run: false },
          ],
        });
      }
      if (path.startsWith(`/workflows/${WORKFLOW}/runs`)) {
        const lane = new URL(`http://local${path}`).searchParams.get("lane");
        const all = [
          runRow("lane-own", "r-a", "run-a", "run-a"),
          runRow("lane-same-base", "r-b", "run-b", "run-b"),
          runRow("lane-unlinked", "r-u", "run-u", "run-u"),
        ];
        return Response.json({ runs: lane ? all.filter((r) => r.lane === lane) : all });
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  // 1. Owner workflow view shows workflow link (acme/wf · skills) with owner controls.
  const { Wrapper } = liveWrapper();
  const wfView = render(<WorkflowPageView workflowId={WORKFLOW} />, { wrapper: Wrapper });
  const wfCard = await screen.findByRole("region", { name: "Loop settings" });
  ensureExpanded(wfCard);
  expect(within(wfCard).getByText("acme/wf · skills")).toBeInTheDocument();
  expect(within(wfCard).getByRole("button", { name: "Change" })).toBeInTheDocument();
  wfView.unmount();

  // 2. Owner lane-own vs lane-same-base preserve full overlapping subfolder paths (packages/a/skills vs packages/b/skills).
  const ownView = render(<WorkflowLaneView workflowId={WORKFLOW} lane="lane-own" />, { wrapper: liveWrapper().Wrapper });
  const ownCard = await screen.findByRole("region", { name: "Loop settings for lane-own" });
  ensureExpanded(ownCard);
  expect(within(ownCard).getByText("acme/wf · packages/a/skills")).toBeInTheDocument();
  expect(within(ownCard).queryByText("acme/wf · packages/b/skills")).toBeNull();
  expect(within(ownCard).getByRole("button", { name: "Unlink" })).toBeInTheDocument();
  ownView.unmount();

  const sameBaseView = render(<WorkflowLaneView workflowId={WORKFLOW} lane="lane-same-base" />, { wrapper: liveWrapper().Wrapper });
  const sameBaseCard = await screen.findByRole("region", { name: "Loop settings for lane-same-base" });
  ensureExpanded(sameBaseCard);
  expect(within(sameBaseCard).getByText("acme/wf · packages/b/skills")).toBeInTheDocument();
  expect(within(sameBaseCard).queryByText("acme/wf · packages/a/skills")).toBeNull();
  sameBaseView.unmount();

  // 3. A lane with no override inherits the workflow folder.
  const unlinkedView = render(<WorkflowLaneView workflowId={WORKFLOW} lane="lane-unlinked" />, { wrapper: liveWrapper().Wrapper });
  const unlinkedCard = await screen.findByRole("region", { name: "Loop settings for lane-unlinked" });
  ensureExpanded(unlinkedCard);
  expect(within(unlinkedCard).getByText("acme/wf · skills")).toBeVisible();
  expect(within(unlinkedCard).getByRole("button", { name: "Override" })).toBeVisible();
  expect(within(unlinkedCard).queryByRole("button", { name: "Unlink" })).toBeNull();
  unlinkedView.unmount();

  // 4. Clearing lane-own leaves workflow and lane-same-base intact, and updates RefineFormView live.
  const clearView = render(<WorkflowLaneView workflowId={WORKFLOW} lane="lane-own" />, { wrapper: liveWrapper().Wrapper });
  const clearCard = await screen.findByRole("region", { name: "Loop settings for lane-own" });
  ensureExpanded(clearCard);
  await user.click(within(clearCard).getByRole("button", { name: "Unlink" }));
  expect(await within(clearCard).findByText("acme/wf · skills")).toBeVisible();
  expect(within(clearCard).getByText("Inherited from workflow")).toBeVisible();
  expect(within(clearCard).queryByRole("button", { name: "Unlink" })).toBeNull();
  expect(writes).toEqual([["DELETE", `/workflows/${WORKFLOW}/repository?lane=lane-own`]]);
  expect(wfLink).toEqual(WF_LINK);
  expect(repositoryForLane({ repository: wfLink, lane_repositories: new Map(Object.entries(laneLinks)) }, "lane-same-base")).toEqual(BETA_LINK);
  clearView.unmount();

  // 5. The form uses the workflow for lane-own and keeps the other override.
  const formView = render(<RefineFormView workflowId={WORKFLOW} draftWorkflowId={WORKFLOW} />, { wrapper: liveWrapper().Wrapper });
  const runSelect = await screen.findByLabelText("Run");
  await screen.findByRole("option", { name: /lane-own · run-a/ });
  await user.selectOptions(runSelect, JSON.stringify(["lane-own", "run-a"]));
  expect(screen.getByText("acme/wf · skills")).toBeVisible();
  await user.type(screen.getByLabelText("Goal"), "Review");
  expect(screen.getByRole("button", { name: "Start" })).toBeEnabled();
  await user.selectOptions(runSelect, JSON.stringify(["lane-same-base", "run-b"]));
  expect(screen.getByText("acme/wf · packages/b/skills")).toBeInTheDocument();
  formView.unmount();

  // 6. Shared role sees read-only lane-same-base without controls and no owner form on RefineFormView.
  viewerOwner = false;
  identityStore.setIdentity({ userId: SHARED, displayName: "Shared", role: "contributor", canReview: false });
  const sharedLane = render(<WorkflowLaneView workflowId={WORKFLOW} lane="lane-same-base" />, { wrapper: liveWrapper().Wrapper });
  const sharedCard = await screen.findByRole("region", { name: "Loop settings for lane-same-base" });
  ensureExpanded(sharedCard);
  expect(within(sharedCard).getByText("acme/wf · packages/b/skills")).toBeInTheDocument();
  expect(within(sharedCard).queryByRole("button", { name: /Link|Change|Unlink/ })).toBeNull();
  sharedLane.unmount();

  const sharedForm = render(<RefineFormView workflowId={WORKFLOW} draftWorkflowId={WORKFLOW} />, { wrapper: liveWrapper().Wrapper });
  expect(await screen.findByText("Only the workflow's owner can start a refinement.")).toBeInTheDocument();
  expect(screen.queryByLabelText("Run")).toBeNull();
  sharedForm.unmount();
});

it("serializes slow PUT followed by remount + DELETE across ViewerQueryClient replacement and drops stale account outcomes", async () => {
  const user = userEvent.setup();
  let releasePut!: (res: Response) => void;
  const order: string[] = [];
  let laneLinks: Record<string, LinkedRepository> = { alpha: ALPHA_OWN_LINK };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "PUT" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        order.push("PUT:start");
        return new Promise<Response>((resolve) => {
          releasePut = (res) => {
            order.push("PUT:end");
            resolve(res);
          };
        });
      }
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        order.push("DELETE");
        laneLinks = {};
        return new Response(null, { status: 204 });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        return Response.json(folderWire({ laneRepositories: { ...laneLinks } }));
      }
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/settings`)) {
        return Response.json(settingsDoc("alpha"));
      }
      if (path === `/refinement/workflows/${WORKFLOW}/database`) return Response.json({ connections: [], is_set: false });
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) {
        return Response.json({ clis: [], choices: [], picks: [] });
      }
      if (path === "/repo-sources") return Response.json(DEFAULT_SOURCES);
      if (path === `/repo-sources/${BETA_SRC}/tree` || path === `/repo-sources/${ALPHA_SRC}/tree`) {
        return Response.json(OVERLAPPING_TREE);
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const tree = (role: "contributor" | "admin") => (
    <IdentityProvider initialIdentity={{ userId: OWNER, displayName: "Owner", role, canReview: role === "admin" }}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree("contributor"));
  const first = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(first);
  await user.click(within(first).getByRole("button", { name: "Change" }));
  await user.selectOptions(await within(first).findByLabelText("Connected repository"), BETA_SRC);
  await user.click(within(first).getByRole("button", { name: "Use the whole repository" }));
  await waitFor(() => expect(order).toEqual(["PUT:start"]));

  // Replace ViewerQueryClient (role change for same owner) and click Unlink while slow PUT is still in flight.
  view.rerender(tree("admin"));
  const second = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(second);
  await user.click(within(second).getByRole("button", { name: "Unlink" }));
  expect(order).toEqual(["PUT:start"]);

  // Finish the old PUT -> queued DELETE runs strictly second and wins.
  await act(async () => {
    releasePut(Response.json(BETA_OWN_LINK));
  });
  expect(await within(second).findByText("Inherited from workflow")).toBeInTheDocument();
  expect(order).toEqual(["PUT:start", "PUT:end", "DELETE"]);
});

it("cancels an older in-flight folder read on write 403 so its late 200 cannot unmask the refusal", async () => {
  const user = userEvent.setup();
  let releaseOldGet!: (res: Response) => void;
  let holdNextGet = false;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        return Response.json({ detail: "Denied" }, { status: 403 });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        if (holdNextGet) {
          return new Promise<Response>((resolve) => {
            releaseOldGet = resolve;
          });
        }
        return Response.json(folderWire({ laneRepositories: { alpha: ALPHA_OWN_LINK } }));
      }
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/settings`)) {
        return Response.json(settingsDoc("alpha"));
      }
      if (path === `/refinement/workflows/${WORKFLOW}/database`) return Response.json({ connections: [], is_set: false });
      if (path.startsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) {
        return Response.json({ clis: [], choices: [], picks: [] });
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const { Wrapper, client } = liveWrapper();
  render(<WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" />, { wrapper: Wrapper });
  const section = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(section);

  // Start an in-flight GET /trace-folders before clicking Unlink -> 403.
  holdNextGet = true;
  const staleRead = client.refetchQueries({ queryKey: traceKeys.folder(OWNER, WORKFLOW), exact: true });
  await waitFor(() => expect(releaseOldGet).toBeDefined());

  await user.click(within(section).getByRole("button", { name: "Unlink" }));
  expect(await screen.findByText("You don't have access to this workflow.")).toBeInTheDocument();

  // Resolve the pre-refusal GET with 200 -> cancelled read must NOT clear keyRefusal or restore Target.
  await act(async () => {
    releaseOldGet(Response.json(folderWire({ laneRepositories: { alpha: ALPHA_OWN_LINK } })));
    await staleRead;
  });
  expect(keyRefusal(client, traceKeys.folder(OWNER, WORKFLOW))).toBeDefined();
  expect(screen.queryByText("acme/alpha · skills")).toBeNull();
  expect(screen.getByText("You don't have access to this workflow.")).toBeInTheDocument();
});

it("keeps workflow and lane write scopes isolated across workflows and drops buffered outcomes on account change", async () => {
  const user = userEvent.setup();
  let releaseDelete!: (res: Response) => void;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        return new Promise<Response>((resolve) => {
          releaseDelete = resolve;
        });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        return Response.json(folderWire({ workflowId: WORKFLOW, laneRepositories: { alpha: ALPHA_OWN_LINK } }));
      }
      if (path === `/trace-folders/${WORKFLOW_2}`) {
        return Response.json(folderWire({ workflowId: WORKFLOW_2, name: "Other", laneRepositories: { alpha: BETA_OWN_LINK } }));
      }
      if (path.startsWith(`/refinement/workflows/`)) {
        const wf = path.includes(WORKFLOW_2) ? WORKFLOW_2 : WORKFLOW;
        if (path.endsWith("/database")) return Response.json({ connections: [], is_set: false });
        if (path.includes("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
        return Response.json(settingsDoc("alpha", true, wf));
      }
      return Response.json({ detail: `unplanned ${path}` }, { status: 500 });
    }),
  );

  const { Wrapper, client } = liveWrapper();
  const view = render(<WorkflowSettingsView workflowId={WORKFLOW} lane="alpha" />, { wrapper: Wrapper });
  const section = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(section);
  await user.click(within(section).getByRole("button", { name: "Unlink" }));
  await waitFor(() => expect(releaseDelete).toBeDefined());

  // Switch accounts before the old DELETE rejects with 403 -> must not poison the workflow or a second workflow.
  act(() => {
    announceAccountChange("account-switch");
  });
  await act(async () => {
    releaseDelete(Response.json({ detail: "Denied" }, { status: 403 }));
    await Promise.resolve();
  });
  expect(keyRefusal(client, traceKeys.folder(OWNER, WORKFLOW))).toBeUndefined();

  // Second workflow renders cleanly and unaffected.
  view.rerender(<WorkflowSettingsView workflowId={WORKFLOW_2} lane="alpha" />);
  const other = await screen.findByRole("region", { name: "Loop settings for alpha" });
  ensureExpanded(other);
  expect(within(other).getByText("acme/beta · whole repository")).toBeInTheDocument();
});

it("skips retired-client cancellation while an in-flight write settles and delivers the buffered 403 to a replacement client", async () => {
  let releaseDelete: ((res: Response) => void) | undefined;
  const captured: { ref: WeakRef<QueryClient> | null } = { ref: null };
  let retiredCancelCalls = 0;

  // Use a plain fetch wrapper (not vi.fn) so mock.results cannot pin settled promises or closures.
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init: RequestInit = {}) => {
    const path = String(input).slice(API_BASE_URL.length);
    if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
      return new Promise<Response>((resolve) => {
        releaseDelete = resolve;
      });
    }
    return Promise.resolve(Response.json({ detail: `unplanned ${path}` }, { status: 500 }));
  });

  /** Capture the mounted QueryClient into a WeakRef without retaining it strongly. */
  function CaptureClient() {
    const client = useQueryClient();
    if (!captured.ref) {
      client.setDefaultOptions({ queries: { retry: false, gcTime: 0 } });
      const origCancel = client.cancelQueries.bind(client);
      client.cancelQueries = (...args) => {
        retiredCancelCalls += 1;
        return origCancel(...args);
      };
      captured.ref = new WeakRef(client);
    }
    return null;
  }

  /** Run View 1 inside an isolated frame so no local binding or userEvent pointer retains client1. */
  async function mountAndRetireClient1() {
    const user = userEvent.setup();
    const view1 = render(
      <ViewerQueryClient>
        <CaptureClient />
        <WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned embedded />
      </ViewerQueryClient>,
    );
    await user.click(screen.getByRole("button", { name: "Unlink" }));
    await waitFor(() => expect(releaseDelete).toBeDefined());
    view1.unmount();
    cleanup();
  }

  await mountAndRetireClient1();
  retiredCancelCalls = 0;
  await act(async () => {
    releaseDelete?.(Response.json({ detail: "Denied" }, { status: 403 }));
    releaseDelete = undefined;
    await new Promise((r) => setTimeout(r, 0));
  });

  expect(retiredCancelCalls).toBe(0);
  expect(captured.ref).not.toBeNull();

  // Even after client1 is retired, client2 receives the buffered 403 and persists it across remount 1 and remount 2.
  vi.stubGlobal("fetch", (input: RequestInfo | URL) => {
    const path = String(input).slice(API_BASE_URL.length);
    if (path === `/trace-folders/${WORKFLOW}`) {
      return Promise.resolve(Response.json({ detail: "Unavailable" }, { status: 503 }));
    }
    return Promise.resolve(Response.json({ detail: `unplanned ${path}` }, { status: 500 }));
  });

  const client2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const Wrapper2 = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client2}>{children}</QueryClientProvider>
  );
  const view2 = render(
    <WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned embedded />,
    { wrapper: Wrapper2 },
  );
  expect(screen.getByText("You don't have access to this workflow.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();

  // Remount 2 on client2 after a 503 refresh still stays refused via client2's zero-revocation-gate.
  await client2
    .fetchQuery({
      queryKey: traceKeys.folder(OWNER, WORKFLOW),
      staleTime: 0,
      queryFn: async () => {
        const res = await fetch(`${API_BASE_URL}/trace-folders/${WORKFLOW}`);
        if (!res.ok) throw Object.assign(new Error("Unavailable"), { status: res.status });
        return res.json();
      },
    })
    .catch(() => undefined);
  view2.rerender(<div />);
  view2.rerender(
    <WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned embedded />,
  );
  expect(screen.getByText("You don't have access to this workflow.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();
});

it("clears the earlier mounted control's saving state when a second mounted control queues an overlapping write on the same scope", async () => {
  const user = userEvent.setup();
  const resolvers: Array<(res: Response) => void> = [];
  let deleteCalls = 0;

  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init: RequestInit = {}) => {
      const path = String(input).slice(API_BASE_URL.length);
      if (init.method === "DELETE" && path === `/workflows/${WORKFLOW}/repository?lane=alpha`) {
        deleteCalls += 1;
        return new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        });
      }
      if (path === `/trace-folders/${WORKFLOW}`) {
        return Promise.resolve(Response.json(folderWire({ laneRepositories: { alpha: ALPHA_OWN_LINK } })));
      }
      return Promise.resolve(Response.json({ detail: `unplanned ${path}` }, { status: 500 }));
    }),
  );

  const client = createQueryClient();
  const Wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(
    <div>
      <div data-testid="mount-a">
        <WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned />
      </div>
      <div data-testid="mount-b">
        <WorkflowRepository workflowId={WORKFLOW} userId={OWNER} lane="alpha" repository={ALPHA_OWN_LINK} owned />
      </div>
    </div>,
    { wrapper: Wrapper },
  );

  const unlinkA = within(screen.getByTestId("mount-a")).getByRole("button", { name: "Unlink" });
  const unlinkB = within(screen.getByTestId("mount-b")).getByRole("button", { name: "Unlink" });

  await user.click(unlinkA);
  await waitFor(() => expect(deleteCalls).toBe(1));
  expect(unlinkA).toBeDisabled();

  await user.click(unlinkB);
  expect(unlinkB).toBeDisabled();

  // Settle first write while second is queued, then settle second write.
  await act(async () => {
    resolvers.shift()?.(new Response(null, { status: 204 }));
  });
  await waitFor(() => expect(deleteCalls).toBe(2));
  await act(async () => {
    resolvers.shift()?.(new Response(null, { status: 204 }));
  });

  await waitFor(() => {
    expect(unlinkA).toBeEnabled();
    expect(unlinkB).toBeEnabled();
  });

  // Earlier control can submit a new write after both settle.
  await user.click(unlinkA);
  await waitFor(() => expect(deleteCalls).toBe(3));
  await act(async () => {
    resolvers.shift()?.(new Response(null, { status: 204 }));
  });
  await waitFor(() => expect(unlinkA).toBeEnabled());
});
