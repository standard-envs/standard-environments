import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterAll, afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";

import { refinementKeys } from "@/data/refinement-client";
import * as statusApi from "@/data/refinement-status-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { EvalLibrary } from "./eval-library";

const USER = identityStore.PRESETS.contributor.userId;
const NOTICE = `refinement_evals:${USER}`;
const REV_ONE = "a".repeat(64);
const REV_TWO = "b".repeat(64);
const UNAVAILABLE = "Refinement is unavailable. Try again later.";
const PACK_PATH = "/refinement/eval-artifacts/state-packs/demo-pack";
const PACK_URL = "/tasks?section=eval-library&view=artifacts&artifactSection=state-packs&artifact=demo-pack";

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

type Answer = { status?: number; body: unknown };

function rawSummary(over: Record<string, unknown> = {}) {
  return {
    section: "state-packs",
    id: "demo-pack",
    name: "Demo Pack",
    description: "Captured initial state",
    source: { kind: "state_pack", id: "demo-pack", gym: "shop", work_repo: "example/shop", base_sha: "abc1234" },
    updated_at: "2026-12-30T10:00:00Z",
    revision: REV_ONE,
    file_count: 3,
    total_bytes: 2048,
    availability: "saved",
    actions: ["preview", "archive"],
    ...over,
  };
}

function rawListPage(items: unknown[], over: Record<string, unknown> = {}) {
  return {
    format: 1,
    items,
    counts: {
      "eval-plans": 1,
      edd: 0,
      "state-packs": 1,
      "eval-builds": 0,
      "state-items": 0,
      total: 2,
    },
    next: null,
    ...over,
  };
}

function rawPackManifest(over: Record<string, unknown> = {}) {
  return {
    schema_version: 1,
    section: "state-packs",
    id: "demo-pack",
    name: "Demo Pack",
    description: "Captured initial state",
    source: { kind: "state_pack", id: "demo-pack", gym: "shop", work_repo: "example/shop", base_sha: "abc1234" },
    privacy: { tier: "shared", sanitized: true, contains_db_dump: false, excluded_count: 2 },
    revision: REV_ONE,
    file_count: 3,
    total_bytes: 2048,
    created_at: "2026-12-29T10:00:00Z",
    saved_at: "2026-12-30T09:00:00Z",
    updated_at: "2026-12-30T10:00:00Z",
    gym: "shop",
    project: "checkout",
    save_id: "save-1",
    captured_at: "not-a-date",
    repo: { work_repo: "example/shop", base_ref: "main", base_sha: "abc1234", issue_count: 4 },
    files: {
      "initial_state/board.json": { bytes: 512, sha256: "1".repeat(64) },
      "initial_state/history.pack": { bytes: 1024, sha256: "2".repeat(64) },
    },
    scenario_files: {
      "scenario/advance.sh": { bytes: 512, sha256: "3".repeat(64), executable: true },
    },
    ...over,
  };
}

/** Route artifact reads and optionally handle a confirmed write. */
function mockBackend(
  handler: (pathname: string, params: URLSearchParams) => Answer | Promise<Answer>,
  post?: (pathname: string, body: unknown) => Answer | Promise<Answer>,
) {
  const calls: { pathname: string; params: URLSearchParams }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const pathname = url.pathname.replace(/^\/api\/ge/, "");
      let answer: Answer;
      if (init?.method === "POST" && post) {
        answer = await post(pathname, JSON.parse(String(init.body)));
      } else {
        if ((init?.method ?? "GET") !== "GET") throw new Error(`unexpected method ${init?.method} ${pathname}`);
        calls.push({ pathname, params: url.searchParams });
        answer = await handler(pathname, url.searchParams);
      }
      return new Response(JSON.stringify(answer.body), {
        status: answer.status ?? 200,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return calls;
}

/** Mount the library at the supplied URL as an authenticated owner. */
function renderLibrary(url = "/tasks?section=eval-library", client?: QueryClient, userId = USER) {
  window.history.replaceState({}, "", url);
  const { client: made, Wrapper } = liveWrapper(client);
  return { client: made, ...render(<EvalLibrary userId={userId} />, { wrapper: Wrapper }) };
}

const dialogPrototype = HTMLDialogElement.prototype;
const nativeShowModal = Object.getOwnPropertyDescriptor(dialogPrototype, "showModal");
const nativeClose = Object.getOwnPropertyDescriptor(dialogPrototype, "close");

beforeAll(/** Supply modal open/close in jsdom; the browser handles focus and modality. */ () => {
  Object.defineProperties(dialogPrototype, {
    showModal: {
      configurable: true,
      value: /** Expose the dialog to accessibility queries. */ function showModal(this: HTMLDialogElement) {
        this.open = true;
      },
    },
    close: {
      configurable: true,
      value: /** Hide the dismissed dialog. */ function close(this: HTMLDialogElement) {
        this.open = false;
      },
    },
  });
});

afterAll(/** Restore the dialog prototype. */ () => {
  if (nativeShowModal) Object.defineProperty(dialogPrototype, "showModal", nativeShowModal);
  else Reflect.deleteProperty(dialogPrototype, "showModal");
  if (nativeClose) Object.defineProperty(dialogPrototype, "close", nativeClose);
  else Reflect.deleteProperty(dialogPrototype, "close");
});

beforeEach(() => {
  vi.spyOn(statusApi, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

it("keeps Tasks as default, switches to Saved artifacts with URL sync, and offers no writes without a selection", async () => {
  const calls = mockBackend((pathname) => {
    if (pathname === "/refinement/eval-library") {
      return { body: { format: 1, library_tasks: [], library_projects: [], total: 0, next: null } };
    }
    if (pathname === "/refinement/eval-artifacts") {
      return {
        body: rawListPage([
          rawSummary(),
          rawSummary({
            section: "eval-plans",
            id: "plan-1",
            name: "Checkout plan",
            description: "Plan for checkout",
            source: { kind: "eval_plan", id: "plan-1" },
          }),
        ]),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary();

  const views = await screen.findByRole("group", { name: "Eval library views" });
  const tasksTab = within(views).getByRole("button", { name: "Tasks" });
  const artifactsTab = within(views).getByRole("button", { name: "Saved artifacts" });
  expect(tasksTab).toHaveAttribute("aria-pressed", "true");
  expect(artifactsTab).toHaveAttribute("aria-pressed", "false");
  expect(await screen.findByText("No eval library tasks yet.")).toBeVisible();
  expect(calls.some((call) => call.pathname === "/refinement/eval-artifacts")).toBe(false);

  artifactsTab.focus();
  await user.keyboard("[Space]");
  expect(artifactsTab).toHaveAttribute("aria-pressed", "true");
  expect(new URLSearchParams(window.location.search).get("view")).toBe("artifacts");
  expect(await screen.findByText("Demo Pack")).toBeVisible();
  expect(screen.getByText("Checkout plan")).toBeVisible();
  expect(screen.getByRole("region", { name: "Upload manual state items" })).toBeVisible();
  expect(screen.queryByRole("button", { name: /Delete/i })).not.toBeInTheDocument();

  const sections = within(screen.getByRole("group", { name: "Artifact sections" }));
  await user.click(sections.getByRole("button", { name: /^Eval plans/ }));
  expect(screen.queryByRole("region", { name: "Upload manual state items" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /^Save\b/i })).not.toBeInTheDocument();

  await user.click(tasksTab);
  expect(new URLSearchParams(window.location.search).get("view")).toBeNull();
  expect(await screen.findByText("No eval library tasks yet.")).toBeVisible();
});

it("filters by section with unfiltered counts, searches by query, and paginates with Show more", async () => {
  let nextPageAvailable = false;
  const calls = mockBackend((pathname, params) => {
    if (pathname === "/refinement/eval-artifacts") {
      if (params.get("before") === "cursor-1") {
        if (!nextPageAvailable) return { status: 503, body: { detail: UNAVAILABLE } };
        return {
          body: rawListPage([rawSummary({ section: "eval-plans", id: "plan-2", name: "Older plan" })], { next: null }),
        };
      }
      if (params.get("section") === "eval-plans") {
        return {
          body: rawListPage([rawSummary({ section: "eval-plans", id: "plan-1", name: "Checkout plan" })], {
            counts: { "eval-plans": 1, edd: 0, "state-packs": 0, "eval-builds": 0, total: 1 },
            next: "cursor-1",
          }),
        };
      }
      return {
        body: rawListPage(
          [
            rawSummary(),
            rawSummary({ section: "eval-plans", id: "plan-1", name: "Checkout plan" }),
          ],
          { next: "cursor-1" },
        ),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts");

  const sectionGroup = await screen.findByRole("group", { name: "Artifact sections" });
  expect(await within(sectionGroup).findByRole("button", { name: /All\s*2/ })).toHaveAttribute("aria-pressed", "true");
  expect(within(sectionGroup).getByRole("button", { name: /Eval plans\s*1/ })).toBeVisible();
  expect(within(sectionGroup).getByRole("button", { name: /EDD\s*0/ })).toBeVisible();
  expect(within(sectionGroup).getByRole("button", { name: /State packs\s*1/ })).toBeVisible();
  expect(within(sectionGroup).getByRole("button", { name: /Eval builds\s*0/ })).toBeVisible();
  expect(within(sectionGroup).getByRole("button", { name: /State items\s*0/ })).toBeVisible();
  expect(calls.some((call) => call.params.getAll("include_sections").includes("state-items"))).toBe(true);

  await user.click(within(sectionGroup).getByRole("button", { name: /Eval plans/ }));
  expect(new URLSearchParams(window.location.search).get("artifactSection")).toBe("eval-plans");
  await waitFor(() => expect(screen.queryByText("Demo Pack")).not.toBeInTheDocument());
  // Unfiltered counts stay shown on other section pills even while narrowed.
  expect(within(sectionGroup).getByRole("button", { name: /State packs\s*1/ })).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Show more" }));
  expect(await screen.findByText("Could not load more saved artifacts.")).toBeVisible();
  expect(screen.getByText("Checkout plan")).toBeVisible();
  nextPageAvailable = true;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Older plan")).toBeVisible();
  expect(calls.filter((call) => call.params.get("before") === "cursor-1")).toHaveLength(2);

  const search = screen.getByRole("searchbox", { name: "Search saved artifacts" });
  await user.type(search, "checkout{Enter}");
  await waitFor(() =>
    expect(calls.some((call) => call.params.get("q") === "checkout" && call.params.get("section") === "eval-plans")).toBe(true),
  );
});

it("keeps section pills usable without counts when the unfiltered list fails", async () => {
  mockBackend((pathname, params) => {
    if (pathname !== "/refinement/eval-artifacts") throw new Error(`unexpected path ${pathname}`);
    if (params.get("section") === "eval-plans") {
      return {
        body: rawListPage([rawSummary({ section: "eval-plans", id: "plan-1", name: "Checkout plan" })], {
          counts: { "eval-plans": 1, edd: 0, "state-packs": 0, "eval-builds": 0, total: 1 },
        }),
      };
    }
    return { status: 503, body: { detail: UNAVAILABLE } };
  });

  renderLibrary("/tasks?section=eval-library&view=artifacts&artifactSection=eval-plans");
  expect(await screen.findByRole("button", { name: "Checkout plan" })).toBeVisible();
  const pills = within(screen.getByRole("group", { name: "Artifact sections" }));
  expect(pills.getByRole("button", { name: /^State packs/ })).toHaveTextContent(/^State packs$/);
  expect(pills.getByRole("button", { name: "All" })).toBeEnabled();
});

it("shows separate files and scenario_files tables, previews text/binary/truncated/withheld without a 10k cap, and copies pinned pull command", async () => {
  const longText = "line-content-".repeat(1000); // > 10,000 characters

  mockBackend((pathname, params) => {
    if (pathname === "/refinement/eval-artifacts") {
      return { body: rawListPage([rawSummary()]) };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack") {
      return {
        body: rawPackManifest({
          files: {
            "initial_state/board.json": { bytes: longText.length, sha256: "1".repeat(64) },
            "initial_state/history.pack": { bytes: 1024, sha256: "2".repeat(64) },
            "initial_state/large.log": { bytes: 300_000, sha256: "4".repeat(64) },
            "initial_state/secret.env": { bytes: 120, sha256: "5".repeat(64) },
          },
        }),
      };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack/file") {
      expect(params.get("revision")).toBe(REV_ONE);
      const filePath = params.get("path");
      if (filePath === "initial_state/board.json") {
        return {
          body: { section: "state-packs", id: "demo-pack", revision: REV_ONE, path: filePath, size: longText.length, binary: false, truncated: false, withheld: false, text: longText },
        };
      }
      if (filePath === "initial_state/history.pack") {
        return {
          body: { section: "state-packs", id: "demo-pack", revision: REV_ONE, path: filePath, size: 1024, binary: true, truncated: false, withheld: false, text: null },
        };
      }
      if (filePath === "initial_state/large.log") {
        return {
          body: { section: "state-packs", id: "demo-pack", revision: REV_ONE, path: filePath, size: 300_000, binary: false, truncated: true, withheld: false, text: "first line\nsecond line" },
        };
      }
      if (filePath === "initial_state/secret.env") {
        return {
          body: { section: "state-packs", id: "demo-pack", revision: REV_ONE, path: filePath, size: 120, binary: false, truncated: false, withheld: true, text: null },
        };
      }
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
  renderLibrary("/tasks?section=eval-library&view=artifacts");

  await user.click(await screen.findByRole("button", { name: /Demo Pack/ }));
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe("state-packs/demo-pack");

  const filesSection = await screen.findByRole("region", { name: "Files" });
  const scenarioSection = screen.getByRole("region", { name: "Scenario files" });
  for (const section of [filesSection, scenarioSection]) {
    expect(section).toHaveClass("bg-panel");
    expect(within(section).getByRole("heading")).toHaveClass("border-b", "border-border-soft");
    expect(within(section).getByRole("list")).not.toHaveClass("divide-y");
  }
  expect(within(filesSection).getByText("initial_state/board.json")).toBeVisible();
  expect(within(scenarioSection).getByText("scenario/advance.sh")).toBeVisible();
  expect(within(scenarioSection).getByText("executable")).toBeVisible();

  const overview = screen.getByRole("region", { name: "State pack overview" });
  expect(within(overview).getByText("Sanitized")).toBeVisible();
  expect(within(overview).getByText("shared")).toBeVisible();
  expect(within(overview).getByText("Browse & pull only")).toBeVisible();
  expect(within(overview).queryByText(/runnable/i)).not.toBeInTheDocument();
  expect(within(overview).getByText("shop")).toBeVisible();
  expect(within(overview).getByText("example/shop")).toBeVisible();
  expect(within(overview).getByText("main")).toBeVisible();
  expect(within(overview).getByText("abc1234")).toBeVisible();
  expect(within(overview).getByText("Excluded: 2")).toBeVisible();
  expect(within(overview).queryByText("not-a-date")).not.toBeInTheDocument();
  const issues = within(overview).getByText("Issues").closest("div");
  expect(issues?.textContent).toContain("4");

  const expectedCmd = `se eval pull 'state-packs' 'demo-pack' --revision '${REV_ONE}'`;
  expect(screen.getByText(expectedCmd)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Copy command" }));
  expect(writeText).toHaveBeenCalledWith(expectedCmd);
  expect(screen.getByRole("button", { name: "Copied" })).toBeVisible();

  await user.click(within(filesSection).getByRole("button", { name: /initial_state\/board\.json/ }));
  const preview = await screen.findByRole("region", { name: /Preview/ });
  expect(preview).toHaveClass("bg-panel");
  expect(within(preview).getByText("initial_state/board.json").parentElement).toHaveClass("border-b", "border-border-soft");
  expect(within(preview).getByText(longText)).toBeVisible();
  expect(screen.queryByText(/limited to 10,000/i)).not.toBeInTheDocument();

  await user.click(within(filesSection).getByRole("button", { name: /initial_state\/history\.pack/ }));
  expect(await within(preview).findByText(/binary file/i)).toBeVisible();

  await user.click(within(filesSection).getByRole("button", { name: /initial_state\/large\.log/ }));
  expect(await within(preview).findByText(/truncated/i)).toBeVisible();
  expect(within(preview).getByText(/first line/)).toBeVisible();

  await user.click(within(filesSection).getByRole("button", { name: /initial_state\/secret\.env/ }));
  expect(await within(preview).findByText(/withheld/i)).toBeVisible();
});

it("renders a state pack that omits privacy and readiness, and recovers a missing artifact", async () => {
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") {
      return { body: rawListPage([rawSummary({ id: "bare-pack", name: "Bare Pack" })]) };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/bare-pack") {
      return {
        body: rawPackManifest({
          id: "bare-pack",
          name: "Bare Pack",
          privacy: {},
          gym: null,
          project: null,
          repo: {},
          source: {},
          files: { "notes.txt": { bytes: 4, sha256: "9".repeat(64) } },
          scenario_files: {},
        }),
      };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/missing") {
      return { status: 404, body: { detail: "Eval artifact not found" } };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/bare-pack");
  const overview = await screen.findByRole("region", { name: "State pack overview" });
  expect(within(overview).getByText("Browse & pull only")).toBeVisible();
  expect(within(overview).queryByText("Sanitized")).not.toBeInTheDocument();
  expect(within(overview).queryByText("Unsanitized")).not.toBeInTheDocument();
  expect(within(overview).queryByText("Prod ready")).not.toBeInTheDocument();
  expect(within(overview).getAllByText("Absent")).toHaveLength(3);
  expect(within(overview).queryByRole("button", { name: /Save/i })).not.toBeInTheDocument();

  cleanup();
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/missing");
  expect(await screen.findByText("Eval artifact not found.")).toBeVisible();
});

const NOT_ACCEPTED = "Refinement could not do this. Reload the page and try again.";

it("offers one-click Reload manifest on 409 file preview conflict and updates revision", async () => {
  let manifestCalls = 0;
  mockBackend((pathname, params) => {
    if (pathname === "/refinement/eval-artifacts") {
      return { body: rawListPage([rawSummary()]) };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack") {
      manifestCalls += 1;
      return { body: rawPackManifest({ revision: manifestCalls === 1 ? REV_ONE : REV_TWO }) };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack/file") {
      if (params.get("revision") === REV_ONE) {
        return { status: 409, body: { detail: NOT_ACCEPTED } };
      }
      return {
        body: { section: "state-packs", id: "demo-pack", revision: REV_TWO, path: "initial_state/board.json", size: 12, binary: false, truncated: false, withheld: false, text: "updated text" },
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/demo-pack");

  const filesSection = await screen.findByRole("region", { name: "Files" });
  await user.click(within(filesSection).getByRole("button", { name: /initial_state\/board\.json/ }));
  expect(
    await screen.findByText("This artifact changed or is unavailable. Reload the manifest to view the latest version."),
  ).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Reload manifest" }));
  expect(await screen.findByText(`se eval pull 'state-packs' 'demo-pack' --revision '${REV_TWO}'`)).toBeVisible();
  expect(await screen.findByText("updated text")).toBeVisible();
});

it("refetches the active preview on Reload manifest when the revision is unchanged", async () => {
  let fileCalls = 0;
  let manifestAnswer: Answer = { body: rawPackManifest({ revision: REV_ONE }) };
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") {
      return { body: rawListPage([rawSummary()]) };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack") {
      return manifestAnswer;
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack/file") {
      fileCalls += 1;
      if (fileCalls === 1) {
        return { status: 409, body: { detail: NOT_ACCEPTED } };
      }
      return {
        body: {
          section: "state-packs",
          id: "demo-pack",
          revision: REV_ONE,
          path: "initial_state/board.json",
          size: 26,
          binary: false,
          truncated: false,
          withheld: false,
          text: "recovered at same revision",
        },
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/demo-pack");

  const filesSection = await screen.findByRole("region", { name: "Files" });
  await user.click(within(filesSection).getByRole("button", { name: /initial_state\/board\.json/ }));
  expect(
    await screen.findByText("This artifact changed or is unavailable. Reload the manifest to view the latest version."),
  ).toBeVisible();

  manifestAnswer = { status: 503, body: { detail: UNAVAILABLE } };
  await user.click(screen.getByRole("button", { name: "Reload manifest" }));
  expect(await screen.findByText("Could not refresh this artifact.")).toBeVisible();
  expect(fileCalls).toBe(1);

  manifestAnswer = { body: rawPackManifest({ revision: REV_ONE }) };
  await user.click(screen.getByRole("button", { name: "Reload manifest" }));
  expect(await screen.findByText("recovered at same revision")).toBeVisible();
});

it("keeps the open manifest and pinned preview when a live manifest refresh fails", async () => {
  let manifestAnswer: Answer = { body: rawPackManifest() };
  const calls = mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") {
      return { body: rawListPage([rawSummary()]) };
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack") {
      return manifestAnswer;
    }
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack/file") {
      return {
        body: {
          section: "state-packs",
          id: "demo-pack",
          revision: REV_ONE,
          path: "initial_state/board.json",
          size: 12,
          binary: false,
          truncated: false,
          withheld: false,
          text: "kept preview",
        },
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/demo-pack");

  const filesSection = await screen.findByRole("region", { name: "Files" });
  await user.click(within(filesSection).getByRole("button", { name: /initial_state\/board\.json/ }));
  expect(await screen.findByText("kept preview")).toBeVisible();

  manifestAnswer = { status: 503, body: { detail: UNAVAILABLE } };
  act(() => emitChange([NOTICE]));

  expect(await screen.findByText("Could not refresh this artifact.")).toBeVisible();
  expect(screen.getByText("kept preview")).toBeVisible();
  expect(screen.getByRole("region", { name: "Scenario files" })).toBeVisible();
  expect(calls.filter(({ pathname }) => pathname.endsWith("/file"))).toHaveLength(1);
});

it("keeps loaded preview text after a failed explicit refetch and retries in place", async () => {
  let previewUnavailable = false;
  const path = "initial_state/board.json";
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") return { body: rawListPage([rawSummary()]) };
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack") return { body: rawPackManifest() };
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack/file") {
      return previewUnavailable
        ? { status: 503, body: { detail: UNAVAILABLE } }
        : {
            body: {
              section: "state-packs", id: "demo-pack", revision: REV_ONE, path,
              size: 12, binary: false, truncated: false, withheld: false, text: "kept preview",
            },
          };
    }
    throw new Error(`unexpected path ${pathname}`);
  });
  const user = userEvent.setup();
  const { client } = renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/demo-pack");
  await user.click(await screen.findByRole("button", { name: /initial_state\/board\.json/ }));
  const preview = within(screen.getByRole("region", { name: `Preview ${path}` }));
  expect(await preview.findByText("kept preview")).toBeVisible();

  previewUnavailable = true;
  const key = refinementKeys.evalArtifactFile(USER, "state-packs", "demo-pack", REV_ONE, path);
  await act(async () => { await client.refetchQueries({ queryKey: key, exact: true }); });

  const failure = await preview.findByRole("alert");
  expect(preview.getByText("kept preview")).toBeVisible();
  expect(failure).toHaveTextContent("Could not refresh this file preview.");

  previewUnavailable = false;
  await user.click(within(failure).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(preview.queryByRole("alert")).not.toBeInTheDocument());
  expect(preview.getByText("kept preview")).toBeVisible();
});

it("recovers from 503 and 404 errors and refreshes live on refinement_evals events", async () => {
  let listAnswer: Answer = { status: 503, body: { detail: UNAVAILABLE } };
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") return listAnswer;
    if (pathname === "/refinement/eval-artifacts/state-packs/missing") {
      return { status: 404, body: { detail: "Eval artifact not found" } };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/missing");

  const unavailableMessage = await screen.findByText(UNAVAILABLE);
  expect(unavailableMessage).toBeVisible();
  expect(await screen.findByText(/not found/i)).toBeVisible();

  listAnswer = { body: rawListPage([rawSummary()]) };
  await user.click(within(unavailableMessage.closest('[role="alert"]')!).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Demo Pack")).toBeVisible();
  expect(streamSubjects()).toContain(NOTICE);

  listAnswer = { body: rawListPage([rawSummary({ name: "Demo Pack Refreshed" })]) };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("Demo Pack Refreshed")).toBeVisible();
});

it.each([
  { section: "eval-plans" },
  { id: "other-pack" },
  { revision: "unverified revision" },
])("withholds a pull command for an invalid manifest (%o)", async (override) => {
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") return { body: rawListPage([rawSummary()]) };
    if (pathname === "/refinement/eval-artifacts/state-packs/demo-pack") {
      return { body: rawPackManifest(override) };
    }
    throw new Error(`unexpected path ${pathname}`);
  });
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifact=state-packs/demo-pack");

  expect(await screen.findByText("Could not load this artifact.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copy command" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Delete" })).not.toBeInTheDocument();
});

it("recovers a committed delete after closing and reopening the confirmation", async () => {
  let deleted = false;
  const requests: unknown[] = [];
  mockBackend((pathname) => {
    if (pathname === PACK_PATH) return { body: rawPackManifest() };
    if (pathname === "/refinement/eval-artifacts") {
      return {
        body: rawListPage(deleted ? [] : [rawSummary()], {
          counts: { "eval-plans": 0, edd: 0, "state-packs": deleted ? 0 : 1, "eval-builds": 0, total: deleted ? 0 : 1 },
        }),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  }, (pathname, body) => {
    expect(pathname).toBe(`${PACK_PATH}/delete`);
    requests.push(body);
    if (!deleted) {
      deleted = true;
      return { status: 503, body: { detail: UNAVAILABLE } };
    }
    if (JSON.stringify(body) !== JSON.stringify(requests[0])) {
      return { status: 404, body: { detail: "Eval artifact not found" } };
    }
    return { body: { section: "state-packs", id: "demo-pack", revision: REV_ONE } };
  });

  const user = userEvent.setup();
  const { client } = renderLibrary(`${PACK_URL}&docs=library`);
  const open = await screen.findByRole("button", { name: "Delete" }, { timeout: 300 });
  await user.click(open);
  const confirm = within(screen.getByRole("dialog", { name: "Delete saved artifact?" }));
  expect(confirm.getByText("state-packs/demo-pack")).toBeVisible();
  expect(confirm.getByText(`${REV_ONE.slice(0, 12)}…`)).toBeVisible();
  expect(requests).toEqual([]);
  await user.click(confirm.getByRole("button", { name: "Keep" }));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(requests).toEqual([]);

  await user.click(open);
  const submit = within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" });
  act(/** Two activations before the pending state can paint. */ () => {
    fireEvent.click(submit);
    fireEvent.click(submit);
  });
  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  expect(requests).toHaveLength(1);
  expect(screen.getByText("initial_state/board.json")).toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe("demo-pack");
  const first = requests[0];
  expect(first).toEqual({ confirm: true, expected_version: REV_ONE, request_id: expect.stringMatching(/^[\da-f-]{36}$/) });

  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Keep" }));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  await user.click(open);
  const reopened = within(screen.getByRole("dialog"));
  await user.click(reopened.getByRole("button", { name: "Retry delete" }));
  await waitFor(() => expect(requests).toEqual([first, first]));
  expect(await screen.findByText("Artifact deleted.")).toBeVisible();
  expect(screen.queryByRole("region", { name: "Artifact detail" })).not.toBeInTheDocument();
  const remaining = new URLSearchParams(window.location.search);
  expect(remaining.has("artifact")).toBe(false);
  expect(remaining.get("artifactSection")).toBe("state-packs");
  expect(remaining.get("docs")).toBe("library");
  expect(client.getQueryData(refinementKeys.evalArtifact(USER, "state-packs", "demo-pack"))).toBeUndefined();
  expect(await screen.findByText("No saved artifacts match.")).toBeVisible();
  expect(await screen.findByRole("button", { name: /State packs\s*0/ })).toBeVisible();
});

it.each(["selected artifact", "section", "search"] as const)("clears the delete notice when changing the %s", async (change) => {
  let deleted = false;
  const other = rawSummary({ id: "other-pack", name: "Other Pack" });
  const calls = mockBackend((pathname, params) => {
    if (pathname === PACK_PATH) return { body: rawPackManifest() };
    if (pathname === "/refinement/eval-artifacts/state-packs/other-pack") {
      return { body: rawPackManifest({ id: "other-pack", name: "Other Pack" }) };
    }
    if (pathname === "/refinement/eval-artifacts") {
      const items = params.get("section") === "eval-plans" || params.has("q")
        ? [] : deleted ? [other] : [rawSummary(), other];
      return { body: rawListPage(items) };
    }
    throw new Error(`unexpected path ${pathname}`);
  }, () => {
    deleted = true;
    return { body: { section: "state-packs", id: "demo-pack", revision: REV_ONE } };
  });
  const user = userEvent.setup();
  renderLibrary(PACK_URL);
  await user.click(await screen.findByRole("button", { name: "Delete" }));
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));
  expect(await screen.findByText("Artifact deleted.")).toBeVisible();

  if (change === "selected artifact") {
    await user.click(screen.getByRole("button", { name: /Other Pack/ }));
    await screen.findByRole("heading", { name: "Other Pack" });
    expect(screen.queryByText("Artifact deleted.")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close" }));
  } else if (change === "section") {
    await user.click(screen.getByRole("button", { name: /Eval plans/ }));
    await waitFor(() => expect(calls.some(({ params }) => params.get("section") === "eval-plans")).toBe(true));
  } else {
    await user.type(screen.getByRole("searchbox", { name: "Search saved artifacts" }), "other words{Enter}");
    await waitFor(() => expect(calls.some(({ params }) => params.get("q") === "other words")).toBe(true));
  }
  expect(screen.queryByText("Artifact deleted.")).not.toBeInTheDocument();
});

it("keeps a lab owner's confirmed revision pinned through a live update and requires a new confirmation after reload", async () => {
  const lab = identityStore.PRESETS.lab;
  identityStore.setIdentity(lab);
  let manifest: Answer = { body: rawPackManifest() };
  let response: Answer = { status: 409, body: { detail: "revision_changed" } };
  const requests: unknown[] = [];
  mockBackend((pathname) => {
    if (pathname === PACK_PATH) return manifest;
    if (pathname === "/refinement/eval-artifacts") return { body: rawListPage([rawSummary()]) };
    throw new Error(`unexpected path ${pathname}`);
  }, (_pathname, body) => {
    requests.push(body);
    return response;
  });
  const user = userEvent.setup();
  renderLibrary(PACK_URL, undefined, lab.userId);
  await user.click(await screen.findByRole("button", { name: "Delete" }));
  const dialog = within(screen.getByRole("dialog"));
  manifest = { body: rawPackManifest({ revision: REV_TWO }) };
  act(() => emitChange([`refinement_evals:${lab.userId}`]));
  expect(await screen.findByText(REV_TWO)).toBeInTheDocument();
  expect(dialog.getByText(`${REV_ONE.slice(0, 12)}…`)).toBeVisible();
  await user.click(dialog.getByRole("button", { name: "Delete" }));
  expect(await dialog.findByRole("alert")).toHaveTextContent("This artifact changed.");
  expect(requests[0]).toMatchObject({ confirm: true, expected_version: REV_ONE });
  expect(dialog.queryByRole("button", { name: "Delete" })).not.toBeInTheDocument();

  await user.click(dialog.getByRole("button", { name: "Keep" }));
  await user.click(screen.getByRole("button", { name: "Delete" }));
  expect(dialog.getByRole("button", { name: "Reload manifest" })).toBeVisible();
  expect(dialog.queryByRole("button", { name: "Delete" })).not.toBeInTheDocument();

  manifest = { status: 503, body: { detail: UNAVAILABLE } };
  await user.click(dialog.getByRole("button", { name: "Reload manifest" }));
  expect(await dialog.findByText("Could not refresh this artifact.")).toBeVisible();
  expect(screen.getByText(REV_TWO)).toBeInTheDocument();
  expect(requests).toHaveLength(1);

  manifest = { body: rawPackManifest({ revision: REV_TWO }) };
  await user.click(dialog.getByRole("button", { name: "Reload manifest" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  expect(requests).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "Delete" }));
  const next = within(screen.getByRole("dialog"));
  expect(next.getByText(`${REV_TWO.slice(0, 12)}…`)).toBeVisible();
  response = { body: { section: "state-packs", id: "demo-pack", revision: REV_TWO } };
  await user.click(next.getByRole("button", { name: "Delete" }));
  expect(await screen.findByText("Artifact deleted.")).toBeVisible();
  expect(requests[1]).toMatchObject({ confirm: true, expected_version: REV_TWO });
  expect(requests[1]).not.toMatchObject({ request_id: (requests[0] as { request_id: string }).request_id });
});

it.each([
  [403, "Add your first and last name in Settings → Profile to contribute.", "Add your first and last name"],
  [404, "Eval artifact not found", "The item could not be found."],
  [409, "artifact_in_use", "This artifact is in use."],
  [409, "artifact_unavailable", "This artifact is unavailable."],
  [409, "request_conflict", "This request conflicts with an earlier change."],
])("keeps the selected manifest and dialog when delete returns %i %s", async (status, detail, message) => {
  mockBackend((pathname) => {
    if (pathname === PACK_PATH) return { body: rawPackManifest() };
    if (pathname === "/refinement/eval-artifacts") return { body: rawListPage([rawSummary()]) };
    throw new Error(`unexpected path ${pathname}`);
  }, () => ({ status, body: { detail } }));
  const user = userEvent.setup();
  renderLibrary(PACK_URL);
  await user.click(await screen.findByRole("button", { name: "Delete" }));
  const dialog = within(screen.getByRole("dialog"));
  await user.click(dialog.getByRole("button", { name: "Delete" }));
  expect(await dialog.findByRole("alert")).toHaveTextContent(message);
  expect(dialog.queryByRole("button", { name: "Retry delete" })).not.toBeInTheDocument();
  expect(dialog.queryByRole("button", { name: "Reload manifest" })).not.toBeInTheDocument();
  await user.click(dialog.getByRole("button", { name: "Keep" }));
  expect(screen.getByText("initial_state/board.json")).toBeVisible();
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe("demo-pack");
});

it("ignores invalid artifact URL parameters safely", async () => {
  const calls = mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") return { body: rawListPage([]) };
    throw new Error(`unexpected path ${pathname}`);
  });

  renderLibrary("/tasks?section=eval-library&view=artifacts&artifactSection=bogus&artifact=../../etc/passwd");
  expect(await screen.findByText("No saved artifacts yet.")).toBeVisible();
  expect(calls).toHaveLength(1);
  expect(calls[0]?.params.get("section")).toBeNull();
});

it("shows the service refusal for a URL-safe artifact ID longer than 96 characters", async () => {
  const id = "a".repeat(97);
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") return { body: rawListPage([]) };
    if (pathname === `/refinement/eval-artifacts/edd/${id}`) {
      return { status: 422, body: { detail: NOT_ACCEPTED } };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  renderLibrary(`/tasks?section=eval-library&view=artifacts&artifact=edd/${id}`);
  expect(await screen.findByText("Could not load this artifact.")).toBeVisible();
});

it("keeps artifact IDs containing .. open when clicked and on deep links", async () => {
  const dottedId = "foo..bar";
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") {
      return { body: rawListPage([rawSummary({ section: "eval-plans", id: dottedId, name: "Dotted Plan" })]) };
    }
    if (pathname === `/refinement/eval-artifacts/eval-plans/${dottedId}`) {
      return {
        body: rawPackManifest({
          section: "eval-plans",
          id: dottedId,
          name: "Dotted Plan",
          scenario_files: undefined,
          files: { "plan.md": { bytes: 10, sha256: "1".repeat(64) } },
        }),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts");

  await user.click(await screen.findByRole("button", { name: /Dotted Plan/ }));
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe(`eval-plans/${dottedId}`);
  const detail = await screen.findByRole("region", { name: "Artifact detail" });
  expect(within(detail).getByText(`se eval pull 'eval-plans' '${dottedId}' --revision '${REV_ONE}'`)).toBeVisible();
});

it("clears a mismatched artifact selection on section switch and keeps matching or All", async () => {
  mockBackend((pathname, params) => {
    if (pathname === "/refinement/eval-artifacts") {
      const plan = rawSummary({ section: "eval-plans", id: "plan-1", name: "Checkout plan" });
      const board = rawSummary({ section: "edd", id: "board-1", name: "Checkout board" });
      const section = params.get("section");
      const items = section === "eval-plans" ? [plan] : section === "edd" ? [board] : [plan, board];
      return { body: rawListPage(items) };
    }
    if (pathname === "/refinement/eval-artifacts/eval-plans/plan-1") {
      return {
        body: rawPackManifest({
          section: "eval-plans",
          id: "plan-1",
          name: "Checkout plan",
          scenario_files: undefined,
          files: { "plan.md": { bytes: 10, sha256: "1".repeat(64) } },
        }),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts");

  await user.click(await screen.findByRole("button", { name: /Checkout plan/ }));
  expect(await screen.findByText(`se eval pull 'eval-plans' 'plan-1' --revision '${REV_ONE}'`)).toBeVisible();
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe("eval-plans/plan-1");

  const pills = within(screen.getByRole("group", { name: "Artifact sections" }));
  await user.click(pills.getByRole("button", { name: /^Eval plans/ }));
  expect(new URLSearchParams(window.location.search).get("artifactSection")).toBe("eval-plans");
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe("eval-plans/plan-1");
  expect(screen.getByRole("region", { name: "Artifact detail" })).toBeVisible();

  await user.click(pills.getByRole("button", { name: /^All/ }));
  expect(new URLSearchParams(window.location.search).get("artifactSection")).toBeNull();
  expect(new URLSearchParams(window.location.search).get("artifact")).toBe("eval-plans/plan-1");
  expect(screen.getByRole("region", { name: "Artifact detail" })).toBeVisible();

  await user.click(pills.getByRole("button", { name: /^EDD/ }));
  expect(new URLSearchParams(window.location.search).get("artifactSection")).toBe("edd");
  expect(new URLSearchParams(window.location.search).get("artifact")).toBeNull();
  expect(screen.queryByRole("region", { name: "Artifact detail" })).not.toBeInTheDocument();

  cleanup();
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifactSection=eval-plans&artifact=plan-1");
  expect(await screen.findByRole("region", { name: "Artifact detail" })).toBeVisible();
  const barePills = within(screen.getByRole("group", { name: "Artifact sections" }));
  await user.click(barePills.getByRole("button", { name: /^EDD/ }));
  expect(new URLSearchParams(window.location.search).get("artifactSection")).toBe("edd");
  expect(new URLSearchParams(window.location.search).get("artifact")).toBeNull();
  expect(screen.queryByRole("region", { name: "Artifact detail" })).not.toBeInTheDocument();
});

it("drops a mismatched artifact on direct URL hydration and keeps one when artifactSection is invalid", async () => {
  const calls = mockBackend((pathname, params) => {
    if (pathname === "/refinement/eval-artifacts") {
      const items = params.get("section") === "edd"
        ? [rawSummary({ section: "edd", id: "board-1", name: "Checkout board" })]
        : [rawSummary({ section: "eval-plans", id: "plan-1", name: "Checkout plan" })];
      return { body: rawListPage(items) };
    }
    if (pathname === "/refinement/eval-artifacts/eval-plans/plan-1") {
      return {
        body: rawPackManifest({
          section: "eval-plans",
          id: "plan-1",
          name: "Checkout plan",
          scenario_files: undefined,
          files: { "plan.md": { bytes: 10, sha256: "1".repeat(64) } },
        }),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  renderLibrary("/tasks?section=eval-library&view=artifacts&artifactSection=edd&artifact=eval-plans/plan-1");
  expect(await screen.findByRole("button", { name: /Checkout board/ })).toBeVisible();
  const pills = within(screen.getByRole("group", { name: "Artifact sections" }));
  expect(pills.getByRole("button", { name: /^EDD/ })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByRole("region", { name: "Artifact detail" })).not.toBeInTheDocument();
  expect(calls.some((call) => call.pathname === "/refinement/eval-artifacts/eval-plans/plan-1")).toBe(false);

  cleanup();
  renderLibrary("/tasks?section=eval-library&view=artifacts&artifactSection=bogus&artifact=eval-plans/plan-1");
  expect(await screen.findByText(`se eval pull 'eval-plans' 'plan-1' --revision '${REV_ONE}'`)).toBeVisible();
  const detail = screen.getByRole("region", { name: "Artifact detail" });
  expect(within(detail).getByText("plan.md")).toBeVisible();
  const fallbackPills = within(screen.getByRole("group", { name: "Artifact sections" }));
  expect(fallbackPills.getByRole("button", { name: /^All/ })).toHaveAttribute("aria-pressed", "true");
});

it("ignores clicking a stale placeholder row from another section while the new section loads", async () => {
  let finishEdd: (() => void) | undefined;
  const calls = mockBackend((pathname, params) => {
    if (pathname === "/refinement/eval-artifacts") {
      if (params.get("section") === "edd") {
        return new Promise<Answer>((resolve) => {
          finishEdd = () =>
            resolve({ body: rawListPage([rawSummary({ section: "edd", id: "board-1", name: "Checkout board" })]) });
        });
      }
      return { body: rawListPage([rawSummary({ section: "eval-plans", id: "plan-1", name: "Checkout plan" })]) };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts");
  await screen.findByRole("button", { name: /Checkout plan/ });

  const pills = within(screen.getByRole("group", { name: "Artifact sections" }));
  await user.click(pills.getByRole("button", { name: /^EDD/ }));
  await waitFor(() => expect(finishEdd).toBeTypeOf("function"));

  await user.click(screen.getByRole("button", { name: /Checkout plan/ }));
  expect(new URLSearchParams(window.location.search).get("artifactSection")).toBe("edd");
  expect(new URLSearchParams(window.location.search).get("artifact")).toBeNull();
  expect(screen.queryByRole("region", { name: "Artifact detail" })).not.toBeInTheDocument();
  expect(calls.some((call) => call.pathname === "/refinement/eval-artifacts/eval-plans/plan-1")).toBe(false);

  finishEdd?.();
  expect(await screen.findByRole("button", { name: /Checkout board/ })).toBeVisible();
});

it("distinguishes legacy list scope when counts omit state-items without fabricating zero", async () => {
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") {
      return {
        body: {
          format: 1,
          items: [rawSummary()],
          counts: { "eval-plans": 1, edd: 0, "state-packs": 1, "eval-builds": 0, total: 2 },
          next: null,
        },
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  renderLibrary("/tasks?section=eval-library&view=artifacts");
  const sectionGroup = await screen.findByRole("group", { name: "Artifact sections" });
  expect(await within(sectionGroup).findByRole("button", { name: /All \(legacy\)\s*2/ })).toBeVisible();
  const stateItemsPill = within(sectionGroup).getByRole("button", { name: "State items" });
  expect(stateItemsPill).toHaveTextContent(/^State items$/);
});

it("mounts the State Pack folder upload panel on All and State packs including empty lists while preserving manual items and navigation", async () => {
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") {
      return {
        body: rawListPage([], {
          counts: { "eval-plans": 0, edd: 0, "state-packs": 0, "eval-builds": 0, "state-items": 0, total: 0 },
        }),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  const user = userEvent.setup();
  renderLibrary("/tasks?section=eval-library&view=artifacts");
  expect(await screen.findByText("No saved artifacts yet.")).toBeVisible();
  expect(screen.getByRole("region", { name: "Upload state pack folder" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Upload manual state items" })).toBeVisible();

  const pills = within(screen.getByRole("group", { name: "Artifact sections" }));
  await user.click(pills.getByRole("button", { name: /^State packs/ }));
  expect(await screen.findByText("No saved artifacts match.")).toBeVisible();
  expect(screen.getByRole("region", { name: "Upload state pack folder" })).toBeVisible();
  expect(screen.queryByRole("region", { name: "Upload manual state items" })).not.toBeInTheDocument();

  await user.click(pills.getByRole("button", { name: /^State items/ }));
  expect(screen.queryByRole("region", { name: "Upload state pack folder" })).not.toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Upload manual state items" })).toBeVisible();

  await user.click(pills.getByRole("button", { name: /^EDD/ }));
  expect(screen.queryByRole("region", { name: "Upload state pack folder" })).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Upload manual state items" })).not.toBeInTheDocument();
});

it("refreshes the saved list live on SSE notices after a State Pack change", async () => {
  let saved = false;
  mockBackend((pathname) => {
    if (pathname === "/refinement/eval-artifacts") {
      const items = saved ? [rawSummary({ id: "fresh-pack", name: "Fresh Pack" })] : [];
      return {
        body: rawListPage(items, {
          counts: { "eval-plans": 0, edd: 0, "state-packs": items.length, "eval-builds": 0, "state-items": 0, total: items.length },
        }),
      };
    }
    throw new Error(`unexpected path ${pathname}`);
  });

  renderLibrary("/tasks?section=eval-library&view=artifacts&artifactSection=state-packs");
  expect(await screen.findByText("No saved artifacts match.")).toBeVisible();
  expect(streamSubjects()).toContain(NOTICE);

  saved = true;
  act(() => {
    emitChange([NOTICE]);
  });
  expect(await screen.findByRole("button", { name: "Fresh Pack" })).toBeVisible();
});
