import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { queryKeys } from "@/data/hooks";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as forkApi from "@/data/custom-benchmarks-client";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { apiUrl, forkedCopy } from "@/data/test-support";

import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { DraftWorkbench } from "./workbench";

const replaceRoute = vi.hoisted(() => vi.fn());
const pushRoute = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: replaceRoute, push: pushRoute }),
}));

const DRAFT_ID = "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd";

function wrapper() {
  installFakeEventSource();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return function Wrapper({ children }: { children: ReactNode }) {
    return <LiveQueryProvider client={client}>{children}</LiveQueryProvider>;
  };
}

function workspaceResponse(
  instruction = "Edit this exact fork instruction.",
  revisionId = "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
  sequence = 1,
  isFork = true,
  appSlugs = ["clock"],
  schemaDigest = `sha256:${"9".repeat(64)}`,
  authorRunStatus = "not_run",
  validityGate: unknown = null,
  state = "draft",
): Response {
  return new Response(
    JSON.stringify({
      draft: {
        draft_id: DRAFT_ID,
        // task_drafts' successor_or_fork CHECK: a draft has a base or a fork parent.
        base_task_id: isFork ? null : "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        forked_from_digest: isFork ? `sha256:${"a".repeat(64)}` : null,
        org: "acme",
        name: "my-private-fork",
        current: {
            revision_id: revisionId,
            sequence,
          manifest_digest: `sha256:${"b".repeat(64)}`,
          harbor_digest: `sha256:${"c".repeat(64)}`,
        },
        contributor_id: "dev-contributor",
        updated_at: "2026-08-22T12:00:00Z",
        state,
        submission_id: null,
        author_run_status: authorRunStatus,
      },
      parent_task_id: isFork
        ? "138920ac-ccea-4887-b7f7-d8e53cd0d2f3"
        : null,
      revision_id: revisionId,
      sequence,
      manifest_digest: `sha256:${"b".repeat(64)}`,
      harbor_digest: `sha256:${"c".repeat(64)}`,
      forked_from_digest: isFork ? `sha256:${"a".repeat(64)}` : null,
      instruction,
      task_toml: '[task]\nname = "acme/my-private-fork"\n',
      app_slugs: appSlugs,
      base_image_id: "b6358f8c-d839-40f9-8139-55d00397e304",
      criteria: {
        aggregation: "weighted_mean",
        criteria: [
          {
            id: "judge-ledger",
            statement: "The ledger balances.",
            kind: "judge",
            path: "tests/ledger/rubric.toml",
            dimension: "ledger",
            function: "judge",
            config: {},
            weight: 1,
            rubric: null,
            shared: false,
          },
        ],
      },
      estimated_usd: 1.25,
      active_job_id: null,
      active_job_status: null,
      active_live_trial_ids: [],
      validity_gate: validityGate,
      config: {
        schema_version: "1.4",
        task: { name: "acme/my-private-fork", version: "1.0.0" },
        artifacts: [],
      },
      tree: {
        entries: [
          { path: "instruction.md", directory: false, digest: `sha256:${"d".repeat(64)}`, size_bytes: instruction.length },
          { path: "environment/", directory: true, digest: null, size_bytes: null },
        ],
        total: 2,
        limit: 2,
        offset: 0,
      },
      diagnostics: [],
      schema_digest: schemaDigest,
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

const BASE_TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const SAVED_TASK_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";

/** `TaskRead` as `GET /tasks/{id}` and `POST /drafts/{id}/versions` return it. */
function taskResponse(taskId: string, overrides: Record<string, unknown> = {}, status = 200) {
  return new Response(
    JSON.stringify({
      task_id: taskId,
      org: "dev-contributor",
      name: "my-private-fork",
      version: 1,
      digest: `sha256:${"e".repeat(64)}`,
      archive_digest: `sha256:${"e".repeat(64)}`,
      state: "accepted",
      provenance: "benchmark_reference",
      visibility: "private",
      contributor_id: "dev-contributor",
      forked_from_digest: `sha256:${"a".repeat(64)}`,
      title: "My private fork",
      summary: null,
      domain: null,
      category: null,
      domains: [],
      capabilities: [],
      environments: [],
      difficulty: null,
      tags: [],
      profile_version: null,
      task_format_version: null,
      has_structured_prompt: false,
      has_golden_trajectory: false,
      app_slugs: [],
      created_at: "2026-09-30T12:00:00Z",
      superseded_by_task_id: null,
      author_run_status: null,
      ...overrides,
    }),
    { status, headers: { "content-type": "application/json" } },
  );
}

/**
 * Serves a successor draft's workspace as production does (a base task, no fork
 * parent), its base task, and `POST /versions`.
 */
function privateForkServer(
  base: Record<string, unknown> = {},
  save: () => Response | Promise<Response> = () =>
    // The API mints a saved private version as a draft.
    taskResponse(SAVED_TASK_ID, { version: 2, state: "draft" }, 201),
) {
  const fetchMock = vi.fn(async (url: string) => {
    if (url === apiUrl(`/tasks/${BASE_TASK_ID}`)) return taskResponse(BASE_TASK_ID, base);
    if (url === apiUrl(`/drafts/${DRAFT_ID}/versions`)) return save();
    return workspaceResponse(undefined, undefined, undefined, false);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The base task of a draft that edits a public task, which keeps Submit. */
function publicBase(url: string): Response | null {
  return url === apiUrl(`/tasks/${BASE_TASK_ID}`)
    ? taskResponse(BASE_TASK_ID, { visibility: "benchmark" })
    : null;
}

afterEach(() => {
  pushRoute.mockReset();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("DraftWorkbench saving a private fork", () => {
  it("saves the next version with no gate or authored run, and opens it", async () => {
    const fetchMock = privateForkServer();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    const save = await screen.findByRole("button", { name: "Save version" });
    expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
    expect(screen.getByText("authored revision: not run")).toBeInTheDocument();
    expect(save).toBeEnabled();
    fireEvent.click(save);

    await waitFor(() => expect(pushRoute).toHaveBeenCalledWith(`/tasks/${SAVED_TASK_ID}`));
    const call = fetchMock.mock.calls.find(
      ([url]) => url === apiUrl(`/drafts/${DRAFT_ID}/versions`),
    ) as unknown as [string, RequestInit];
    expect(call[1]).toMatchObject({ method: "POST" });
    expect(JSON.parse(call[1].body as string)).toEqual({
      expected_revision_id: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
    });
  });

  // Principal, 2026-11-12: a narrow draft header scrolled Harbor checks out of view.
  it("wraps the header onto more rows instead of scrolling it sideways", async () => {
    privateForkServer();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    const name = await screen.findByText("my-private-fork");
    const header = name.closest(".workspace-header");
    expect(header).toHaveClass("flex-wrap", "min-h-[45px]");
    expect(header).not.toHaveClass("h-[45px]", "overflow-x-auto");
    expect(name).toHaveClass("whitespace-nowrap");
  });

  it("reads the draft's personal org as the person, with the raw org/name on hover", async () => {
    const draft = (await workspaceResponse().json()) as { draft: { org: string } };
    draft.draft.org = "dev-contributor";
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(draft)));
    vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(
      new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]]),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    const person = await screen.findByText("Dev Contributor");
    expect(person).toHaveClass("font-sans");
    expect(person.closest("[title]")).toHaveAttribute("title", "dev-contributor/my-private-fork");
    expect(screen.getByText("my-private-fork")).toBeInTheDocument();
  });

  // Code review, PR 577: the superseded version's cached preview kept its Edit.
  it("marks the superseded version's cached preview stale after a save", async () => {
    privateForkServer();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const baseKey = queryKeys.previewWorkspace(BASE_TASK_ID, "dev-contributor");
    client.setQueryData(baseKey, { cached: true });

    render(
      <QueryClientProvider client={client}>
        <DraftWorkbench draftId={DRAFT_ID} />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Save version" }));

    await waitFor(() => expect(pushRoute).toHaveBeenCalledWith(`/tasks/${SAVED_TASK_ID}`));
    expect(client.getQueryState(baseKey)?.isInvalidated).toBe(true);
  });

  // Code review, PR 577: an edit made while a save was in flight became a newer
  // revision the saved version never held, and the save then opened that version.
  it("locks every draft editor while a version is saving", async () => {
    privateForkServer({}, () => new Promise<Response>(() => {}));

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const textboxes = await screen.findAllByRole("textbox");
    expect(textboxes.some((box) => !(box as HTMLTextAreaElement).disabled)).toBe(true);
    fireEvent.click(await screen.findByRole("button", { name: "Save version" }));

    await waitFor(() => {
      for (const box of screen.getAllByRole("textbox")) expect(box).toBeDisabled();
    });
  });

  // Code review, PR 577: a slow save that finished after the reader left still
  // pulled them onto the saved version.
  it("drops the post-save redirect once the workbench unmounts", async () => {
    let finish: (response: Response) => void = () => undefined;
    privateForkServer(
      {},
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    fireEvent.click(await screen.findByRole("button", { name: "Save version" }));
    await screen.findByRole("button", { name: "Saving…" });
    cleanup();
    finish(taskResponse(SAVED_TASK_ID, { version: 2, state: "draft" }, 201));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(pushRoute).not.toHaveBeenCalled();
  });

  // Code review, PR 577: a version saved while an edit was still being written
  // could mint the revision before it, then open a version without the edit.
  it("holds Save version while a draft write is in flight", async () => {
    const fetchMock = privateForkServer();
    const serve = fetchMock.getMockImplementation()!;
    // The helper's mock takes only a URL; this one also reads the method.
    fetchMock.mockImplementation(((url: string, init?: RequestInit) =>
      init?.method === "PUT"
        ? new Promise<Response>(() => undefined)
        : serve(url)) as unknown as typeof serve);

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const save = await screen.findByRole("button", { name: "Save version" });
    expect(save).toBeEnabled();
    const instruction = await screen.findByDisplayValue("Edit this exact fork instruction.");
    fireEvent.change(instruction, { target: { value: "A later edit." } });
    fireEvent.blur(instruction);
    await waitFor(() =>
      expect(
        (fetchMock.mock.calls as unknown as [string, RequestInit?][]).some(
          ([, init]) => init?.method === "PUT",
        ),
      ).toBe(true),
    );

    await waitFor(() => expect(save).toBeDisabled());
  });

  // Code review, PR 577: text typed inside the instruction's autosave delay could
  // be skipped by an immediate Save version, which posted the older revision.
  it("never saves a version past instruction text typed just before the click", async () => {
    const fetchMock = privateForkServer();
    const serve = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(((url: string, init?: RequestInit) =>
      init?.method === "PUT"
        ? new Promise<Response>(() => undefined)
        : serve(url)) as unknown as typeof serve);
    const user = userEvent.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const save = await screen.findByRole("button", { name: "Save version" });
    const instruction = await screen.findByDisplayValue("Edit this exact fork instruction.");
    await user.type(instruction, " More.");
    await user.click(save);

    const calls = fetchMock.mock.calls as unknown as [string, RequestInit?][];
    expect(calls.some(([url, init]) => String(url).endsWith("/versions") && init?.method === "POST")).toBe(false);
    expect(calls.some(([, init]) => init?.method === "PUT")).toBe(true);
  });

  // Code review, PR 577: staged Harbor edits live only in the editor, so Save version
  // minted the older revision and its redirect discarded them.
  it("holds Save version while Harbor edits are staged", async () => {
    const fetchMock = privateForkServer();
    const user = userEvent.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const save = await screen.findByRole("button", { name: "Save version" });
    expect(save).toBeEnabled();
    await user.type(screen.getByRole("textbox", { name: "New text file path" }), "notes.md");
    await user.click(screen.getByRole("button", { name: "Add" }));

    expect(save).toBeDisabled();
    await user.click(save);
    const calls = fetchMock.mock.calls as unknown as [string, RequestInit?][];
    expect(calls.some(([url]) => String(url).endsWith("/versions"))).toBe(false);
  });

  it("shows why a save was refused", async () => {
    privateForkServer(
      {},
      () =>
        new Response(
          JSON.stringify({ detail: "draft changed since it was read; reload before saving" }),
          { status: 409, headers: { "content-type": "application/json" } },
        ),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    fireEvent.click(await screen.findByRole("button", { name: "Save version" }));

    expect(
      await screen.findByText(
        "Save failed: draft changed since it was read; reload before saving",
      ),
    ).toHaveRole("alert");
    expect(pushRoute).not.toHaveBeenCalled();
  });

  it("offers neither Submit nor Save version until the base task is known", async () => {
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === apiUrl(`/tasks/${BASE_TASK_ID}`)) return new Promise<Response>(() => {});
        return workspaceResponse(
          undefined,
          undefined,
          undefined,
          false,
          undefined,
          undefined,
          "completed",
          {
            nop_reward: 0,
            oracle_reward: 1,
            nop_exceptions: 0,
            oracle_exceptions: 0,
            gate_error: null,
            canary_present: true,
            schema_valid: true,
            quality_check_passed: true,
            checked_at: "2026-08-29T12:00:00Z",
            passed: true,
            outcome: "passing",
          },
        );
      }),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByRole("button", { name: "Checking…" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save version" })).not.toBeInTheDocument();
  });

  // Code review, PR 577: a failed refetch of an already-known base swapped Save
  // version for a disabled "Checking…" with no way back but a reload.
  it("keeps Save version when a known base fails to refetch, with a Retry", async () => {
    privateForkServer();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <DraftWorkbench draftId={DRAFT_ID} />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("button", { name: "Save version" })).toBeEnabled();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        url === apiUrl(`/tasks/${BASE_TASK_ID}`)
          ? new Response(JSON.stringify({ detail: "unavailable" }), { status: 503 })
          : workspaceResponse(undefined, undefined, undefined, false),
      ),
    );

    await client.invalidateQueries({ queryKey: ["draft-base"] });

    expect(await screen.findByText(/Could not load the task this draft edits/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save version" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it.each([
    ["a shared base", { visibility: "shared" }],
    ["a collaborative base", { visibility: "collaborative" }],
    ["someone else's base", { contributor_id: "dev-reviewer" }],
  ])("offers no Submit for %s, only a fork", async (_label, base) => {
    privateForkServer(base);

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByRole("button", { name: "Fork to edit" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save version" })).not.toBeInTheDocument();
  });

  it("retries only the draft open after a fork succeeded, never forking twice", async () => {
    privateForkServer({ visibility: "shared" });
    const fork = vi.spyOn(forkApi, "forkTasks").mockResolvedValue({
      forks: [forkedCopy(SAVED_TASK_ID)],
      benchmark: null,
    });
    const open = vi
      .spyOn(authoringApi, "openTaskDraft")
      .mockRejectedValueOnce(new Error("draft unavailable"))
      .mockResolvedValue(DRAFT_ID);

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    fireEvent.click(await screen.findByRole("button", { name: "Fork to edit" }));
    expect(
      await screen.findByText(/Forked, but its draft did not open: draft unavailable/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));

    await waitFor(() => expect(pushRoute).toHaveBeenCalledWith(`/tasks/drafts/${DRAFT_ID}`));
    expect(fork).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledTimes(2);
  });

  it("forks a shared base into a private copy and opens a draft on it", async () => {
    privateForkServer({ visibility: "shared" });
    const fork = vi.spyOn(forkApi, "forkTasks").mockResolvedValue({
      forks: [forkedCopy(SAVED_TASK_ID)],
      benchmark: null,
    });
    const open = vi.spyOn(authoringApi, "openTaskDraft").mockResolvedValue(DRAFT_ID);

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    fireEvent.click(await screen.findByRole("button", { name: "Fork to edit" }));

    await waitFor(() => expect(pushRoute).toHaveBeenCalledWith(`/tasks/drafts/${DRAFT_ID}`));
    expect(fork).toHaveBeenCalledWith([BASE_TASK_ID], { kind: "none" });
    expect(open).toHaveBeenCalledWith(SAVED_TASK_ID);
  });

  it.each(["rfq_submitted", "benchmark", "listed"])(
    "keeps Submit for an edit of a %s task",
    async (visibility) => {
    privateForkServer({ visibility });

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByRole("button", { name: "Submit" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save version" })).not.toBeInTheDocument();
    },
  );

  it("disables Save version on someone else's draft, which only its author saves", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        const body = await workspaceResponse().json();
        body.draft.contributor_id = "dev-reviewer";
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    const save = await screen.findByRole("button", { name: "Save version" });
    expect(save).toBeDisabled();
    expect(save).toHaveAttribute("title", "Only this draft's author can save it");
  });

  it("saves a fork draft, which has no base task, without review", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => workspaceResponse()));

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByRole("button", { name: "Save version" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
  });
});

describe("DraftWorkbench", () => {
  it("rechecks lane readiness in the draft workbench", /** Verify that a draft can use Docker once its daemon comes back. */ async () => {
    vi.stubGlobal("fetch", vi.fn(/** Serve the draft workspace outside the readiness query. */ async () => workspaceResponse()));
    const docker = {
      provider: "docker", label: "Local Docker", description: "this worker (docker or gke)",
      acceptsDrafts: true, ready: true, reason: null,
    };
    const readiness = vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness")
      .mockResolvedValueOnce({ lanes: [{ ...docker, ready: false, reason: "daemon stopped" }] })
      .mockResolvedValue({ lanes: [docker] });
    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    const lanes = within(await screen.findByRole("combobox", { name: "run on" }));
    await lanes.findByRole("option", { name: /daemon stopped/ });
    await userEvent.click(screen.getByRole("button", { name: "Recheck readiness" }));
    await lanes.findByRole("option", { name: docker.description });
    expect(readiness).toHaveBeenCalledTimes(2);
  });

  it.each(["pending", "running"] as const)(
    "pauses readiness while a draft run is %s and refreshes the reopened picker",
    /** Keep the active job open, then finish it and check the picker's catch-up read. */
    async (status) => {
      const job: api.PlatformJob = {
        id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
        submittedAt: "2026-08-29T12:00:00Z",
        kind: "harbor_run", status, environment: "docker",
        cancelRequestedAt: null, estimatedUsd: 1, trialIds: [], liveTrialIds: [],
      };
      vi.spyOn(api, "fetchActiveJob").mockResolvedValue(job);
      const fetchJob = vi.spyOn(api, "fetchJob").mockResolvedValue(job);
      vi.spyOn(api, "fetchJobLogs").mockResolvedValue([]);
      vi.stubGlobal("fetch", vi.fn(/** Serve the draft workspace while the job state changes. */ async () => workspaceResponse()));
      const docker = {
        provider: "docker", label: "Local Docker", description: "this worker (docker or gke)",
        acceptsDrafts: true, ready: true, reason: null,
      };
      const readiness = vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness")
        .mockResolvedValue({ lanes: [{ ...docker, ready: false, reason: "daemon stopped" }] });
      render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

      expect(await screen.findByRole("heading", { name: "Run in progress" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Recheck readiness" })).not.toBeInTheDocument();
      await act(/** Confirm the active run view's subscription. */ async () => { markReady(); });
      expect(readiness).toHaveBeenCalled();
      const reads = readiness.mock.calls.length;
      await act(/** Deliver notices only for the subjects the confirmed stream requested. */ async () => {
        if (streamSubjects().includes("lane_readiness")) emitChange(["lane_readiness"]);
      });
      expect(readiness).toHaveBeenCalledTimes(reads);

      readiness.mockResolvedValue({ lanes: [docker] });
      fetchJob.mockResolvedValue({ ...job, status: "succeeded" });
      await act(/** Notify the draft workbench that the job reached its terminal state. */ async () => { emitChange([`job:${job.id}`]); });

      const lanes = within(await screen.findByRole("combobox", { name: "run on" }));
      expect(lanes.getByRole("option", { name: /daemon stopped/ })).toBeInTheDocument();
      await act(/** Confirm the reopened picker's subject so the stale option can refresh. */ async () => { markReady(); });
      expect(await lanes.findByRole("option", { name: docker.description })).toBeEnabled();
      expect(readiness).toHaveBeenCalledTimes(reads + 1);
    },
  );

  it("hides a lane that refuses draft subjects from the run-on select (229d)", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => workspaceResponse()));
    vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({
      lanes: [
        {
          provider: "docker",
          label: "Local Docker",
          description: "this worker (docker or gke)",
          acceptsDrafts: true,
          ready: true,
          reason: null,
        },
        {
          provider: "gcpbatch",
          label: "GCP Batch",
          description: "GCP Batch (private VM pair)",
          acceptsDrafts: false,
          ready: true,
          reason: null,
        },
      ],
    });

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    const select = await screen.findByLabelText("run on");
    await waitFor(() => {
      expect(
        within(select).getByText("this worker (docker or gke)"),
      ).toBeInTheDocument();
    });
    expect(
      within(select).queryByText(/GCP Batch/),
    ).not.toBeInTheDocument();
  });

  it("offers no continue-until-budget control: the draft's task.toml decides", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => workspaceResponse()));

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    await screen.findAllByRole("button", { name: /run/i });
    expect(
      screen.queryByRole("checkbox", { name: "Keep agent working until time budget" }),
    ).toBeNull();
  });

  it("treats a cloned draft as authored and blocks submission until its exact revision runs", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => publicBase(url) ?? workspaceResponse(undefined, undefined, undefined, false)),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(
      await screen.findByText("authored revision: not run"),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Harness" })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Submit" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Submit" })).toHaveAttribute(
      "title",
      "Run this exact authored revision before submitting",
    );
  });

  it("keeps submission blocked after an authored run until the validity gate passes", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        publicBase(url) ??
        workspaceResponse(
          "Edit this exact fork instruction.",
          undefined,
          undefined,
          false,
          undefined,
          undefined,
          "completed",
        ),
      ),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(
      await screen.findByText("authored revision: run completed"),
    ).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Submit" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Submit" })).toHaveAttribute(
      "title",
      "Validity gate must pass first",
    );
  });

  it("refetches the authored lifecycle when an exact-revision run becomes active", async () => {
    const pendingJob: api.PlatformJob = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      submittedAt: "2026-08-29T12:00:00Z",
      kind: "harbor_run",
      status: "pending",
      environment: "docker",
      cancelRequestedAt: null,
      estimatedUsd: 1,
      trialIds: [],
      liveTrialIds: [],
    };
    let revealActive: (job: api.PlatformJob) => void = () => undefined;
    vi.spyOn(api, "fetchActiveJob").mockImplementation(
      () => new Promise((resolve) => { revealActive = resolve; }),
    );
    vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    let workspaceReads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith(`/drafts/${DRAFT_ID}/workspace`)) {
        workspaceReads += 1;
        return workspaceResponse(
          undefined,
          undefined,
          undefined,
          undefined,
          undefined,
          undefined,
          workspaceReads === 1 ? "not_run" : "running",
        );
      }
      return workspaceResponse();
    }));

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    expect(await screen.findByText("authored revision: not run")).toBeInTheDocument();

    revealActive(pendingJob);

    expect(
      await screen.findByText("authored revision: run in progress"),
    ).toBeInTheDocument();
    expect(workspaceReads).toBeGreaterThanOrEqual(2);
  });

  it("restores retained diagnostics for an exact failed draft run", async () => {
    const job: api.PlatformJob = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      submittedAt: "2026-08-29T12:00:00Z",
      kind: "harbor_run", status: "failed", environment: "docker",
      cancelRequestedAt: null, estimatedUsd: 1, trialIds: [], liveTrialIds: [],
      draftRevisionId: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
    };
    const active = vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    vi.spyOn(api, "fetchJob").mockResolvedValue(job);
    vi.spyOn(api, "fetchJobLogs").mockResolvedValue([{
      phase: "execution", path: "harbor.log", status: "available",
      content: "draft failed before trial creation", truncated: false,
    }]);
    vi.stubGlobal("fetch", vi.fn(async () => workspaceResponse()));
    render(<DraftWorkbench draftId={DRAFT_ID} initialJobId={job.id} />, { wrapper: wrapper() });
    expect(await screen.findByText("draft failed before trial creation")).toBeInTheDocument();
    expect(active).not.toHaveBeenCalled();
    expect(new URL(window.location.href).searchParams.get("job")).toBe(job.id);
    fireEvent.click(screen.getByRole("button", { name: "New run" }));
    expect(replaceRoute).toHaveBeenCalledWith(`/tasks/drafts/${DRAFT_ID}`);
  });

  it("enables submission when the tracked authored run completes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const pendingJob: api.PlatformJob = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      submittedAt: "2026-08-29T12:00:00Z",
      kind: "harbor_run",
      status: "pending",
      environment: "docker",
      cancelRequestedAt: null,
      estimatedUsd: 1,
      trialIds: [],
      liveTrialIds: [],
    };
    const completedJob = { ...pendingJob, status: "succeeded" as const };
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(pendingJob);
    vi.spyOn(api, "fetchJob")
      .mockResolvedValueOnce(pendingJob)
      .mockResolvedValue(completedJob);
    let workspaceReads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const base = publicBase(String(input));
      if (base) return base;
      if (String(input).endsWith(`/drafts/${DRAFT_ID}/workspace`)) {
        workspaceReads += 1;
        return workspaceResponse(
          undefined,
          undefined,
          undefined,
          false,
          undefined,
          undefined,
          workspaceReads > 2 ? "completed" : "running",
          {
            nop_reward: 0,
            oracle_reward: 1,
            nop_exceptions: 0,
            oracle_exceptions: 0,
            gate_error: null,
            canary_present: true,
            schema_valid: true,
            quality_check_passed: true,
            checked_at: "2026-08-29T12:00:00Z",
            passed: true,
            outcome: "passing",
          },
        );
      }
      return workspaceResponse();
    }));

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    expect(await screen.findByText("authored revision: run in progress"))
      .toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(api.fetchJob).toHaveBeenCalledTimes(1);
    expect(screen.getByText("authored revision: run in progress")).toBeInTheDocument();
    await act(async () => { emitChange([`job:${pendingJob.id}`]); });

    expect(await screen.findByText("authored revision: run completed"))
      .toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Submit" })).toBeEnabled();
  });

  it("refetches a successful submission and disables repeat submission", async () => {
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    const passingGate = {
      nop_reward: 0,
      oracle_reward: 1,
      nop_exceptions: 0,
      oracle_exceptions: 0,
      gate_error: null,
      canary_present: true,
      schema_valid: true,
      quality_check_passed: true,
      checked_at: "2026-08-29T12:00:00Z",
      passed: true,
      outcome: "passing",
    };
    let submitted = false;
    let workspaceReads = 0;
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/review/submissions") && init?.method === "POST") {
        submitted = true;
        return new Response("{}", {
          status: 201,
          headers: { "content-type": "application/json" },
        });
      }
      const base = publicBase(url);
      if (base) return base;
      if (url.endsWith(`/drafts/${DRAFT_ID}/workspace`)) {
        workspaceReads += 1;
        return workspaceResponse(
          undefined,
          undefined,
          undefined,
          false,
          undefined,
          undefined,
          "completed",
          passingGate,
          submitted ? "submitted" : "draft",
        );
      }
      return workspaceResponse();
    });
    vi.stubGlobal("fetch", fetch);
    const user = (await import("@testing-library/user-event")).default.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const submit = await screen.findByRole("button", { name: "Submit" });
    expect(submit).toBeEnabled();
    await user.click(submit);

    expect(await screen.findByRole("button", { name: "Submit" })).toHaveAttribute(
      "title",
      "This revision has already been submitted",
    );
    expect(screen.getByRole("button", { name: "Submit" })).toBeDisabled();
    expect(workspaceReads).toBeGreaterThanOrEqual(2);
  });

  it("blocks preview and compile when the rendered schema differs from the draft", async () => {
    const currentDigest = `sha256:${"8".repeat(64)}`;
    const fetch = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      void _init;
      const url = String(input);
      if (url.endsWith("/authoring/task-schema")) {
        return new Response(JSON.stringify({
          harbor_version: "0.21.0",
          schema_version: "1.4",
          schema_digest: currentDigest,
          root: {
            type: "object",
            properties: { artifacts: { title: "Artifacts", type: "array", items: { type: "string" } } },
          },
        }), { status: 200 });
      }
      if (url.endsWith("/app-catalog/base-images?origin=platform")) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url.includes("/catalog/apps?")) {
        return new Response(JSON.stringify({ items: [], total: 0, limit: 200, offset: 0 }), { status: 200 });
      }
      return workspaceResponse();
    });
    vi.stubGlobal("fetch", fetch);
    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByText("The draft schema changed. Reload before compiling.")).toBeInTheDocument();
    vi.useFakeTimers();
    const artifacts = screen.getByLabelText("Artifacts");
    fireEvent.change(artifacts, { target: { value: '["/tmp/result"]' } });
    fireEvent.blur(artifacts);
    const save = screen.getByRole("button", { name: "Save changes" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(screen.getByText("The draft schema changed. Reload before compiling.")).toBeInTheDocument();
    expect(save).toBeDisabled();
    expect(fetch.mock.calls.some(([input]) => /\/(preview|compile)$/.test(String(input)))).toBe(false);
  });

  it("renders schema sections, previews operations, and compiles without a catalog", async () => {
    const fetch = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      void _init;
      const url = String(input);
      if (url.endsWith("/authoring/task-schema")) {
        return new Response(JSON.stringify({
          harbor_version: "0.21.0",
          schema_version: "1.4",
          schema_digest: `sha256:${"9".repeat(64)}`,
          root: {
            type: "object",
            properties: {
              schema_version: { title: "Schema Version", type: "string", default: "1.4" },
              task: {
                $ref: "#/$defs/PackageInfo",
              },
              artifacts: { title: "Artifacts", type: "array", items: { type: "string" } },
            },
            $defs: {
              PackageInfo: {
                type: "object",
                required: ["name", "version"],
                properties: {
                  name: { title: "Name", type: "string" },
                  version: { title: "Version", type: "string" },
                },
              },
            },
          },
        }), { status: 200 });
      }
      if (url.endsWith("/app-catalog/base-images?origin=platform")) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url.includes("/catalog/apps?")) {
        return new Response(JSON.stringify({ items: [], total: 0, limit: 200, offset: 0 }), { status: 200 });
      }
      if (url.endsWith(`/drafts/${DRAFT_ID}/preview`)) {
        return new Response(JSON.stringify({
          task_toml: 'schema_version = "1.4"\nartifacts = ["/tmp/result"]\n',
          config: {
            schema_version: "1.4",
            task: { name: "acme/my-private-fork", version: "1.0.0" },
            artifacts: ["/tmp/result"],
          },
          diagnostics: [],
          valid: true,
          would_change: true,
        }), { status: 200 });
      }
      if (url.endsWith(`/drafts/${DRAFT_ID}/compile`)) {
        return new Response(JSON.stringify({
          draft: {
            draft_id: DRAFT_ID,
            base_task_id: null,
            org: "acme",
            name: "my-private-fork",
            current: {
              revision_id: "f9469e6b-8100-475a-b64f-132576118cc3",
              sequence: 2,
              manifest_digest: `sha256:${"e".repeat(64)}`,
              harbor_digest: `sha256:${"f".repeat(64)}`,
            },
          },
          task_toml: 'schema_version = "1.4"\nartifacts = ["/tmp/result"]\n',
          config: { schema_version: "1.4", artifacts: ["/tmp/result"] },
          diagnostics: [],
          changed: true,
        }), { status: 200 });
      }
      return workspaceResponse();
    });
    vi.stubGlobal("fetch", fetch);
    const user = (await import("@testing-library/user-event")).default.setup();
    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByText("Harbor 0.21.0 · schema 1.4")).toBeInTheDocument();
    expect(screen.getByLabelText("Name")).toBeDisabled();
    expect(screen.getByText("Files")).toBeInTheDocument();
    expect(screen.getByText("task.toml preview")).toBeInTheDocument();
    await user.upload(
      screen.getByLabelText("Upload Harbor YAML"),
      new File(["artifacts:\n  - /tmp/from-yaml\n"], "task.yaml", { type: "application/yaml" }),
    );
    await vi.waitFor(() => expect(fetch.mock.calls.some(([input, init]) =>
      String(input).endsWith(`/drafts/${DRAFT_ID}/preview`)
      && String(init?.body).includes("/tmp/from-yaml"),
    )).toBe(true));
    const artifacts = screen.getByLabelText("Artifacts");
    await vi.waitFor(() => expect(artifacts).toHaveValue('[\n  "/tmp/result"\n]'));
    fireEvent.change(artifacts, { target: { value: '["/tmp/result"]' } });
    fireEvent.blur(artifacts);
    expect(await screen.findByText('artifacts = ["/tmp/result"]', { exact: false })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(fetch).toHaveBeenCalledWith(
      apiUrl(`/drafts/${DRAFT_ID}/compile`),
      expect.objectContaining({ method: "POST" }),
    );
    const previewRequest = fetch.mock.calls.find(([input]) => String(input).endsWith(`/drafts/${DRAFT_ID}/preview`));
    const compileRequest = fetch.mock.calls.find(([input]) => String(input).endsWith(`/drafts/${DRAFT_ID}/compile`));
    expect(JSON.parse(String(previewRequest?.[1]?.body))).toMatchObject({
      schema_digest: `sha256:${"9".repeat(64)}`,
    });
    expect(JSON.parse(String(compileRequest?.[1]?.body))).toMatchObject({
      schema_digest: `sha256:${"9".repeat(64)}`,
    });
  });

  it("loads the coherent returned draft without unsupported criteria controls", async () => {
    const fetch = vi.fn().mockResolvedValue(workspaceResponse());
    vi.stubGlobal("fetch", fetch);

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByDisplayValue("Edit this exact fork instruction."))
      .toBeInTheDocument();
    expect(screen.queryByText("The ledger balances.")).not.toBeInTheDocument();
    expect(screen.getByText("my-private-fork")).toBeInTheDocument();
    expect(screen.getByText(/a21c4102-86f0/)).toBeInTheDocument();
    const comparisonLink = screen.getByRole("link", {
      name: "Compare with parent",
    });
    expect(comparisonLink).toHaveAttribute(
      "href",
      `/tasks/drafts/${DRAFT_ID}/compare`,
    );
    expect(comparisonLink).not.toHaveClass("button-secondary");
    expect(comparisonLink).toHaveClass("inline-flex");
    expect(fetch).toHaveBeenCalledWith(
      apiUrl(`/drafts/${DRAFT_ID}/workspace`),
      {
        method: "GET",
        headers: {},
        signal: expect.any(AbortSignal),
      },
    );
  });

  it("browses selector metadata before selection and applies a credential-safe app set", async () => {
    const baseImageId = "b6358f8c-d839-40f9-8139-55d00397e304";
    const otherBaseImageId = "7b6334ce-5bec-4f81-a01d-9c2a777accd5";
    const clockAppId = "42d0d0a4-4fe8-4795-89d8-b21ed96b5147";
    const ledgerAppId = "e02f09d9-4d9a-4dd1-806a-ed4eecc2bb70";
    const nextRevision = "f9469e6b-8100-475a-b64f-132576118cc3";
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/app-catalog/base-images?origin=platform")) {
        return new Response(
          JSON.stringify({
            items: [
              {
                image_id: otherBaseImageId,
                reference: "ge-standard:1.0.0",
                origin: "platform",
              },
              {
                image_id: baseImageId,
                reference: "ge-minimal:0.1.0",
                origin: "platform",
              },
            ],
          }),
          { status: 200 },
        );
      }
      if (url.endsWith("/catalog/apps?limit=200&offset=0")) {
        return new Response(
          JSON.stringify({
            items: [
              {
                app_id: clockAppId,
                slug: "clock",
                name: "Clock",
                description: "Reads the current time",
                version: "0.1.0",
                domains: ["productivity"],
                tools: [
                  {
                    name: "read-time",
                    description: "Reads time",
                    is_destructive: false,
                  },
                ],
                credentials: [],
                is_stateful: false,
              },
              {
                app_id: ledgerAppId,
                slug: "ledger",
                name: "Ledger",
                description: "Maintains account state",
                version: "1.0.0",
                domains: ["accounting"],
                tools: [
                  {
                    name: "erase-ledger",
                    description: "Deletes ledger rows",
                    is_destructive: true,
                  },
                ],
                credentials: [
                  {
                    env_var: "LEDGER_TOKEN",
                    description: "Required per-run token",
                    required: true,
                    third_party_api: true,
                  },
                ],
                is_stateful: true,
              },
            ],
            total: 2,
            limit: 50,
            offset: 0,
          }),
          { status: 200 },
        );
      }
      if (init?.method === "PUT" && url.endsWith(`/drafts/${DRAFT_ID}/apps`)) {
        return new Response(
          JSON.stringify({
            draft: {
              draft_id: DRAFT_ID,
              base_task_id: null,
              org: "acme",
              name: "my-private-fork",
              current: {
                revision_id: nextRevision,
                sequence: 2,
                manifest_digest: `sha256:${"d".repeat(64)}`,
                harbor_digest: `sha256:${"e".repeat(64)}`,
              },
            },
            selection: { app_slugs: ["clock"] },
            build: {
              status: "pending",
              spec_digest: `sha256:${"f".repeat(64)}`,
              image: "ge-composed:ffffffffffffffffffffffffffffffff",
              error: null,
            },
          }),
          { status: 202 },
        );
      }
      return fetch.mock.calls.filter(([called]) =>
        String(called).endsWith(`/drafts/${DRAFT_ID}/workspace`),
      ).length === 1
        ? workspaceResponse("Pick safe apps.", undefined, 1, false, [])
        : workspaceResponse("Pick safe apps.", nextRevision, 2, false, ["clock"]);
    });
    vi.stubGlobal("fetch", fetch);
    const user = (await import("@testing-library/user-event")).default.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByRole("heading", { name: "App catalog" })).toBeInTheDocument();
    expect(screen.getByText("erase-ledger")).toBeInTheDocument();
    expect(screen.getByText("Destructive")).toBeInTheDocument();
    expect(screen.getByText("LEDGER_TOKEN")).toBeInTheDocument();
    expect(screen.getByText("Required per-run token")).toBeInTheDocument();
    expect(screen.getByText(/Stateful app.*artifact/i)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /Select Ledger/ })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Certified base image" })).toHaveValue(
      baseImageId,
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Filter apps by domain" }),
      "accounting",
    );
    expect(screen.queryByRole("checkbox", { name: /Select Clock/ })).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /Select Ledger/ })).toBeInTheDocument();
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Filter apps by domain" }),
      "all",
    );

    await user.click(screen.getByRole("checkbox", { name: /Select Clock/ }));
    await user.click(screen.getByRole("button", { name: "Apply app selection" }));

    expect(await screen.findByText("1 apps")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith(
      apiUrl(`/drafts/${DRAFT_ID}/apps`),
      {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
          base_image_id: baseImageId,
          app_ids: [clockAppId],
          wire_state_dumps: true,
        }),
        signal: expect.any(AbortSignal),
      },
    );
  });

  it("keeps comparison opt-in and absent from a non-fork draft", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        workspaceResponse(
          "Edit a standalone draft.",
          "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
          1,
          false,
        ),
      ),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByDisplayValue("Edit a standalone draft."))
      .toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Compare with parent" }),
    ).not.toBeInTheDocument();
  });

  it("renders generic unavailable and categorical storage failure without partial editor", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          code: "authoring_not_found",
          detail: "private draft secret-name does not exist",
        }),
        { status: 404 },
      ),
    );
    vi.stubGlobal("fetch", fetch);

    const hidden = render(<DraftWorkbench draftId={DRAFT_ID} />, {
      wrapper: wrapper(),
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Draft is unavailable.",
    );
    expect(screen.queryByText(/secret-name/)).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    hidden.unmount();

    fetch.mockResolvedValue(
      new Response(
        JSON.stringify({
          code: "authoring_storage_unavailable",
          detail: "object store /private/path is unavailable",
        }),
        { status: 503 },
      ),
    );
    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Draft storage is unavailable. Try again.",
    );
    expect(screen.queryByText(/private\/path/)).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  });

  it("writes the returned draft through the narrow document action", async () => {
    const nextRevision = "f9469e6b-8100-475a-b64f-132576118cc3";
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PUT") {
        return new Response(
          JSON.stringify({
            draft_id: DRAFT_ID,
            base_task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
            forked_from_digest: `sha256:${"a".repeat(64)}`,
            org: "acme",
            name: "my-private-fork",
            current: {
              revision_id: nextRevision,
              sequence: 2,
              manifest_digest: `sha256:${"b".repeat(64)}`,
              harbor_digest: `sha256:${"c".repeat(64)}`,
            },
          }),
          { status: 200 },
        );
      }
      return fetch.mock.calls.length === 1
        ? workspaceResponse()
        : workspaceResponse("Updated exact instruction", nextRevision, 2);
    });
    vi.stubGlobal("fetch", fetch);
    const user = (await import("@testing-library/user-event")).default.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const editor = await screen.findByDisplayValue(
      "Edit this exact fork instruction.",
    );
    await user.clear(editor);
    await user.type(editor, "Updated exact instruction");
    await user.tab();

    expect(
      await screen.findByDisplayValue("Updated exact instruction"),
    ).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith(
      apiUrl(`/drafts/${DRAFT_ID}/files/instruction.md`),
      {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
          content: "Updated exact instruction",
        }),
        signal: expect.any(AbortSignal),
      },
    );
    expect(await screen.findByText(/f9469e6b-8100/)).toBeInTheDocument();
  });

  it("shows the current revision and reload or retry guidance after a stale draft write", async () => {
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/app-catalog/base-images?origin=platform")) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url.endsWith("/catalog/apps?limit=200&offset=0")) {
        return new Response(
          JSON.stringify({ items: [], total: 0, limit: 200, offset: 0 }),
          { status: 200 },
        );
      }
      if (init?.method === "PUT") {
        return new Response(
          JSON.stringify({
            code: "revision_conflict",
            detail: "draft revision is stale",
            current_revision_id: "f9469e6b-8100-475a-b64f-132576118cc3",
          }),
          { status: 409 },
        );
      }
      return workspaceResponse();
    });
    vi.stubGlobal("fetch", fetch);
    const user = (await import("@testing-library/user-event")).default.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const editor = await screen.findByDisplayValue(
      "Edit this exact fork instruction.",
    );
    await user.clear(editor);
    await user.type(editor, "Newer local instruction");
    await user.tab();

    expect(
      await screen.findByText(
        "Revision f9469e6b-8100-475a-b64f-132576118cc3 is current. Reload, then retry your preserved edit.",
      ),
    ).toHaveAttribute("role", "alert");
    expect(editor).toHaveValue("Newer local instruction");
  });
});
