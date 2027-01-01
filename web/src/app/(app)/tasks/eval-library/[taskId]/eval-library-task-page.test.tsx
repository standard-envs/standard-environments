import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { UNAVAILABLE } from "@/components/workflow-refinement";
import { refinementKeys } from "@/data/refinement-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { AT, evalRecord, gateRecord, note, taskRecord, trialRecord } from "../../evals/eval-records.test-support";
import { EvalLibraryTaskPageView } from "./eval-library-task-page";

const USER = identityStore.PRESETS.contributor.userId;
const NOTICE = `refinement_evals:${USER}`;
const TASK_UUID = "cd14d2fa-f954-5a59-9c54-2d8aba279e27";
const PREV_UUID = "11111111-2222-5333-8444-555555555555";
const VAR_UUID = "aaaaaaaa-bbbb-5ccc-8ddd-eeeeeeeeeeee";
const EVAL_ID = "eval-library-1";
const MAP_EVAL = "eval-map-1";
const WORKFLOW_ID = "2ee6c36c-8c09-424b-98ec-0de6dc79a267";
const PR_OK = "https://github.com/example-org/notes/pull/42";
const PR_UNCONFIRMED = "https://github.com/example-org/notes/pull/43";

type Answer = { status?: number; body: unknown };

/** One library task record in the service's format 1 shape. */
function libraryTask(over: Record<string, unknown> = {}) {
  return {
    id: TASK_UUID,
    eval: EVAL_ID,
    name: "close_duplicates",
    org: "acme",
    type: "mac",
    status: "held",
    reason: note("A person has to judge this round."),
    setup: null,
    created_at: AT,
    updated_at: "2026-12-24T10:00:00Z",
    project: {
      key: "repo:example-org/notes",
      label: "example-org/notes",
      repository: "example-org/notes",
      workflow: WORKFLOW_ID,
      workflow_name: "Notes workflow",
      lane: "web",
      skill: "notes",
      folder: "skills/notes",
    },
    round: "round-1",
    refinements: ["round-1", "round-2"],
    retry_of: "eval-prev-0",
    from_map: MAP_EVAL,
    previous: PREV_UUID,
    variation_of: VAR_UUID,
    has_map: true,
    map_eval: MAP_EVAL,
    published: true,
    publications: [
      {
        repository: "example-org/notes",
        repository_id: 47,
        branch: "eval/close-duplicates",
        commit: "abc1234567890",
        path: "evals/close_duplicates",
        pull_request: PR_OK,
        action: "accept",
        at: "2026-12-24T10:00:00Z",
        unconfirmed: false,
      },
      {
        repository: "example-org/notes",
        repository_id: 47,
        branch: "eval/close-retry",
        commit: "def9876543210",
        path: "evals/close_duplicates",
        pull_request: PR_UNCONFIRMED,
        action: "take",
        at: "2026-12-23T12:00:00Z",
        unconfirmed: true,
      },
      {
        repository: "example-org/notes",
        repository_id: 47,
        branch: "eval/unsafe",
        commit: "000111222333",
        path: null,
        pull_request: "javascript:alert(1)",
        action: "accept",
        at: "2026-12-23T11:00:00Z",
        unconfirmed: false,
      },
    ],
    files: { status: "available", count: 4, binary_count: 1, truncated_count: 1, archive: "available" },
    ...over,
  };
}

/** One full Eval library task detail response matching `records-v1.json`. */
function libraryDetail(
  taskOver: Record<string, unknown> = {},
  evalOver: Record<string, unknown> = {},
  files: Record<string, unknown>[] = [
    { path: "instruction.md", size: 42, binary: false, truncated: false },
    { path: "tests/test_outputs.py", size: 88, binary: false, truncated: false },
    { path: "large.txt", size: 300_000, binary: false, truncated: true },
    { path: "data.bin", size: 128, binary: true, truncated: false },
  ],
  gates: unknown[] = [
    gateRecord(1, "held", "A person has to judge this round.", {
      eval: EVAL_ID,
      task_id: TASK_UUID,
      trials: [trialRecord("nop", { reward: 0 }), trialRecord("oracle", { reward: 1 })],
    }),
  ],
) {
  const task = libraryTask(taskOver);
  return {
    format: 1,
    library_tasks: [task],
    evals: [evalRecord({ id: EVAL_ID, status: "held", type: task.type, actions: [], ...evalOver })],
    tasks: [taskRecord({ id: TASK_UUID, eval: EVAL_ID, name: task.name, status: task.status })],
    gates,
    library_files: files,
  };
}

/** Stub refinement status, library detail, reasons, file text and build saves. */
function app(options: {
  status?: Answer;
  detail?: Answer;
  reasons?: Answer;
  files?: Record<string, Answer>;
} = {}) {
  const state = {
    status: options.status ?? { body: { configured: true } },
    detail: options.detail ?? { body: libraryDetail() },
    reasons: options.reasons ?? {
      body: {
        drafts: [],
        rounds: [
          {
            task: "close_duplicates",
            task_id: TASK_UUID,
            number: 1,
            problems: ["Check the output ordering."],
            criteria: [{ id: "format", explanation: "Missing summary row." }],
          },
        ],
      },
    },
    files: {
      "instruction.md": { body: { binary: false, truncated: false, text: "# Close duplicates" } },
      "tests/test_outputs.py": { body: { binary: false, truncated: false, text: "def test_ok(): assert True" } },
      "large.txt": { body: { binary: false, truncated: true, text: "first 256 KB" } },
      ...(options.files ?? {}),
    } as Record<string, Answer>,
    detailRequests: [] as string[],
    fileRequests: [] as string[],
    save: { body: { section: "eval-builds", id: "saved.build-1", revision: "a".repeat(64) } } as Answer,
    saveRequests: [] as unknown[],
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname.replace(/^\/api\/ge/, "");
    let answer: Answer;
    if (path === "/refinement/status") {
      answer = state.status;
    } else if (path.startsWith("/refinement/eval-library/")) {
      state.detailRequests.push(path);
      answer = state.detail;
    } else if (path === `/refinement/evals/${EVAL_ID}/reasons`) {
      answer = state.reasons;
    } else if (path === `/refinement/evals/${EVAL_ID}/tasks/${TASK_UUID}/files`) {
      const requested = url.searchParams.get("path") ?? "";
      state.fileRequests.push(requested);
      answer = state.files[requested] ?? { status: 404, body: { detail: "Not found" } };
    } else if (path === `/refinement/eval-artifacts/eval-builds/${TASK_UUID}/save` && init?.method === "POST") {
      state.saveRequests.push(JSON.parse(String(init.body)));
      answer = state.save;
    } else {
      throw new Error(`unexpected fetch ${path}${url.search}`);
    }
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  }));
  return state;
}

/** Mount the detail view inside the test live-events provider. */
function renderTask(taskId = TASK_UUID) {
  const { client, Wrapper } = liveWrapper();
  return { client, ...render(<EvalLibraryTaskPageView taskId={taskId} />, { wrapper: Wrapper }) };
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

it("saves an owned build with the same request ID after an unreadable receipt and links to the artifact", async () => {
  const lab = identityStore.PRESETS.lab;
  identityStore.setIdentity(lab);
  const state = app();
  const receipt = state.save;
  state.save = { body: { section: "eval-builds", id: "incomplete" } };
  const { client } = renderTask();
  const list = refinementKeys.evalArtifacts(lab.userId, { section: "eval-builds" });
  client.setQueryData(list, { pages: [], pageParams: [] });
  const otherList = refinementKeys.evalArtifacts(USER);
  client.setQueryData(otherList, { pages: [], pageParams: [] });
  const user = userEvent.setup();

  const submit = await screen.findByRole("button", { name: "Save to library" }, { timeout: 300 });
  act(/** Two activations before the pending state can paint. */ () => {
    fireEvent.click(submit);
    fireEvent.click(submit);
  });
  expect(await screen.findByRole("alert")).toHaveTextContent(/could not confirm/i);
  expect(state.saveRequests).toHaveLength(1);
  expect(screen.getByRole("heading", { name: "close_duplicates" })).toBeVisible();
  expect(client.getQueryState(list)?.isInvalidated).toBe(false);
  const first = state.saveRequests[0];
  expect(first).toEqual({ request_id: expect.stringMatching(/^[\da-f-]{36}$/) });

  state.save = receipt;
  await user.click(screen.getByRole("button", { name: "Retry save" }));
  expect(await screen.findByRole("link", { name: "Open saved artifact" })).toHaveAttribute(
    "href", "/tasks?section=eval-library&view=artifacts&artifactSection=eval-builds&artifact=saved.build-1",
  );
  expect(state.saveRequests).toEqual([first, first]);
  expect(client.getQueryState(list)?.isInvalidated).toBe(true);
  expect(client.getQueryState(otherList)?.isInvalidated).toBe(false);
});

it.each([
  [403, "A browser session is required.", "A browser session is required.", "Save to library"],
  [404, "Eval artifact not found", "The item could not be found.", "Save to library"],
  [409, "artifact_unavailable", "This artifact is unavailable.", "Save to library"],
  [503, UNAVAILABLE, UNAVAILABLE, "Retry save"],
])("keeps build details when save returns %i", async (status, detail, message, button) => {
  const state = app();
  state.save = { status, body: { detail } };
  renderTask();
  await userEvent.click(await screen.findByRole("button", { name: "Save to library" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(screen.getByRole("heading", { name: "close_duplicates" })).toBeVisible();
  expect(screen.getByRole("link", { name: "PR #42" })).toBeVisible();
  expect(screen.getByRole("button", { name: button })).toBeEnabled();
  expect(screen.queryByRole("link", { name: "Open saved artifact" })).not.toBeInTheDocument();
});

it("renders task metadata, provenance, safe PR history, map link, gate rounds, and files with Tests filter", async () => {
  const state = app();
  renderTask();

  expect(await screen.findByRole("heading", { name: "close_duplicates" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Evals" })).toHaveAttribute("href", "/tasks?section=evals");
  expect(screen.getByRole("link", { name: "Open eval" })).toHaveAttribute("href", `/tasks/evals/${EVAL_ID}`);
  expect(screen.getByText(/acme · team · claude · model-a · high/)).toBeInTheDocument();

  const provenance = screen.getByRole("region", { name: "Provenance" });
  expect(within(provenance).getByRole("link", { name: "Notes workflow" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WORKFLOW_ID}`,
  );
  expect(within(provenance).getByRole("link", { name: "web" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WORKFLOW_ID}/lanes/web`,
  );
  expect(within(provenance).getAllByRole("link", { name: "round-1" })[0]).toHaveAttribute(
    "href",
    `/tasks/workflows/${WORKFLOW_ID}/rounds/round-1`,
  );
  expect(within(provenance).getByRole("link", { name: "round-2" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WORKFLOW_ID}/rounds/round-2`,
  );
  expect(within(provenance).getByRole("link", { name: "eval-prev-0" })).toHaveAttribute(
    "href",
    "/tasks/evals/eval-prev-0",
  );
  expect(within(provenance).getByRole("link", { name: MAP_EVAL })).toHaveAttribute(
    "href",
    `/tasks/evals/${MAP_EVAL}`,
  );
  expect(within(provenance).getByRole("link", { name: VAR_UUID })).toHaveAttribute(
    "href",
    `/tasks/eval-library/${VAR_UUID}`,
  );
  expect(within(provenance).getByRole("link", { name: PREV_UUID })).toHaveAttribute(
    "href",
    `/tasks/eval-library/${PREV_UUID}`,
  );
  expect(within(provenance).getByRole("link", { name: "View workflow map" })).toHaveAttribute(
    "href",
    `/tasks/evals/${MAP_EVAL}`,
  );

  const pubs = screen.getByRole("region", { name: "Publication & PR history" });
  expect(within(pubs).getByRole("link", { name: "PR #42" })).toHaveAttribute("href", PR_OK);
  expect(within(pubs).getByRole("link", { name: "PR #43" })).toHaveAttribute("href", PR_UNCONFIRMED);
  expect(within(pubs).getAllByText("Confirmed").length).toBeGreaterThanOrEqual(1);
  expect(within(pubs).getByText("Unconfirmed")).toBeInTheDocument();
  expect(within(pubs).queryByRole("link", { name: /javascript/i })).toBeNull();

  const gates = screen.getByRole("region", { name: "Gate rounds" });
  expect(await within(gates).findByText("Check the output ordering.")).toBeInTheDocument();
  expect(within(gates).getByText("format: Missing summary row.")).toBeInTheDocument();

  const files = screen.getByRole("region", { name: "Task files" });
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("# Close duplicates"));
  expect(within(files).getByRole("button", { name: "Raw / download" })).toBeInTheDocument();

  await userEvent.click(within(files).getByRole("button", { name: "Tests (1)" }));
  await waitFor(() => expect(files.querySelector("pre code")?.textContent).toBe("def test_ok(): assert True"));
  expect(within(files).queryByRole("button", { name: /instruction\.md/ })).toBeNull();

  await userEvent.click(within(files).getByRole("button", { name: "All files (4)" }));
  await userEvent.click(within(files).getByRole("button", { name: /large\.txt/ }));
  expect(await within(files).findByText("cut at 256 KB; no download of part of a file")).toBeInTheDocument();
  expect(within(files).queryByRole("button", { name: "Raw / download" })).toBeNull();

  await userEvent.click(within(files).getByRole("button", { name: /data\.bin/ }));
  expect(await within(files).findByText("A binary file; not shown, so there is no download.")).toBeInTheDocument();
  expect(state.fileRequests).not.toContain("data.bin");
});

it("shows withheld file text cleanly without Copy or Download and handles empty Tests filter", async () => {
  app({
    detail: {
      body: libraryDetail(
        { publications: [], has_map: false, map_eval: null, variation_of: "eval-var-9", previous: null },
        {},
        [
          { path: "instruction.md", size: 20, binary: false, truncated: false },
          { path: "secret.txt", size: 20, binary: false, truncated: false, withheld: true },
        ],
      ),
    },
    files: {
      "instruction.md": { body: { binary: false, truncated: false, text: null } },
    },
  });
  renderTask();

  expect(await screen.findByRole("heading", { name: "close_duplicates" })).toBeInTheDocument();
  expect(screen.getByText("Not published yet.")).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "View workflow map" })).toBeNull();
  expect(screen.getByRole("link", { name: "eval-var-9" })).toHaveAttribute("href", "/tasks/evals/eval-var-9");

  const files = screen.getByRole("region", { name: "Task files" });
  expect(
    await within(files).findByText("This file's text is withheld and cannot be shown or downloaded."),
  ).toBeInTheDocument();
  expect(within(files).queryByRole("button", { name: "Copy" })).toBeNull();
  expect(within(files).queryByRole("button", { name: "Raw / download" })).toBeNull();

  await userEvent.click(within(files).getByRole("button", { name: "Tests (0)" }));
  expect(within(files).getByText("No test files in this task.")).toBeInTheDocument();
});

it.each([
  ["still_running", "The eval has yet to end and save its files."],
  ["files_lost", "The eval's files are no longer kept."],
  ["withheld", "This task's files are withheld."],
])("shows %s file availability state cleanly", async (fileStatus, message) => {
  app({
    detail: {
      body: libraryDetail(
        { files: { status: fileStatus, count: 0, binary_count: 0, truncated_count: 0, archive: fileStatus } },
        {},
        [],
      ),
    },
  });
  renderTask();

  const files = await screen.findByRole("region", { name: "Task files" });
  expect(within(files).getByText(message)).toBeInTheDocument();
});

it("gates on RefinementAvailability when refinement is off or refused", async () => {
  const off = app({ status: { body: { configured: false } } });
  renderTask();
  expect(await screen.findByText("Refinement is not switched on yet.")).toBeInTheDocument();
  expect(off.detailRequests).toEqual([]);
  expect(streamSubjects()).toEqual([]);

  cleanup();
  const refused = app({ status: { status: 403, body: { detail: "Forbidden" } } });
  renderTask();
  expect(await screen.findByText("You don’t have access to refinements.")).toBeInTheDocument();
  expect(refused.detailRequests).toEqual([]);
});

it("handles 404 not-found, 503 unavailable with Retry, and uppercase UUID normalization", async () => {
  const state = app({ detail: { status: 404, body: { detail: "Eval not found" } } });
  renderTask(TASK_UUID.toUpperCase());

  expect(await screen.findByText("Task not found.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(state.detailRequests).toEqual([`/refinement/eval-library/${TASK_UUID}`]);

  cleanup();
  const failing = app({ detail: { status: 503, body: { detail: "Unavailable" } } });
  renderTask();
  expect(await screen.findByText(UNAVAILABLE)).toBeInTheDocument();

  failing.detail = { body: libraryDetail() };
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { name: "close_duplicates" })).toBeInTheDocument();
});

it("refreshes live on refinement_evals and isolates state when switching viewers", async () => {
  const state = app();
  renderTask();

  expect(await screen.findByRole("heading", { name: "close_duplicates" })).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));

  state.detail = { body: libraryDetail({ status: "gated" }) };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("Gated")).toBeInTheDocument();

  state.detail = { status: 404, body: { detail: "Eval not found" } };
  act(() => identityStore.setIdentity(identityStore.PRESETS.lab));
  expect(await screen.findByText("Task not found.")).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "close_duplicates" })).toBeNull();
});

it("renders setup_draft missing lines even when rounds omit task_id and keeps loaded task on refresh error until 404 clears it", async () => {
  const state = app({
    detail: {
      body: libraryDetail(
        {
          status: "setup_draft",
          setup: { missing: 2, next: 1 },
          type: "single",
          publications: [],
        },
        {},
        [],
        [gateRecord(1, "rejected", "Setup incomplete.", { eval: EVAL_ID, task: "other_name", task_id: null })],
      ),
    },
    reasons: {
      body: {
        drafts: [
          {
            task: "close_duplicates",
            task_id: TASK_UUID,
            missing: ["Install sqlite3", "Add seed fixture"],
            next: ["Pin package version"],
          },
        ],
        rounds: [],
      },
    },
  });
  renderTask();

  expect(await screen.findByText("Needs setup: 2 things missing")).toBeInTheDocument();
  expect(await screen.findByText("Install sqlite3")).toBeInTheDocument();
  expect(screen.getByText("Pin package version")).toBeInTheDocument();

  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  state.detail = { status: 503, body: { detail: "Unavailable" } };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("Could not refresh this task.")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "close_duplicates" })).toBeInTheDocument();

  state.detail = { status: 404, body: { detail: "Eval not found" } };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("Task not found.")).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "close_duplicates" })).toBeNull();
});
