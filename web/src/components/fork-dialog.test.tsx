import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { type ReactNode, StrictMode, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";

import { ForkDialog, type ForkCandidate } from "./fork-dialog";

const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";
const DIGEST = `sha256:${"a".repeat(64)}`;
const REMEDY = "Finish billing setup in Settings, then retry.";

afterEach(() => {
  vi.unstubAllGlobals();
});

/** A stable task id for candidate `index`. */
function taskId(index: number): string {
  return `00000000-0000-4000-8000-${index.toString().padStart(12, "0")}`;
}

/** A benchmark task the dialog can fork, in one domain. */
function candidate(index: number, domain: string | null = "software_computing"): ForkCandidate {
  return {
    id: taskId(index),
    org: "acme",
    name: `task-${index}`,
    title: `Task ${index}`,
    primaryDomainKey: domain,
    primaryCapabilityKey: domain ? "coding_software_maintenance" : null,
  };
}

/** A fork of task `id` as POST /forks returns it. */
function forkWire(id: string) {
  return {
    task_id: id,
    org: "dev-contributor",
    name: `task-${Number(id.slice(-12))}-fork`,
    version: 1,
    digest: DIGEST,
    archive_digest: DIGEST,
    state: "accepted",
    provenance: "benchmark_reference",
    visibility: "private",
    contributor_id: "dev-contributor",
    forked_from_digest: DIGEST,
    title: "Fork",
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
  };
}

/** The caller's benchmark as the API returns it, holding `taskCount` tasks. */
function benchmarkWire(taskCount: number, name = "Tuning set") {
  return {
    benchmark_id: BENCHMARK_ID,
    owner_id: "dev-contributor",
    name,
    description: "",
    visibility: "private",
    domain_keys: ["software_computing"],
    capability_keys: ["coding_software_maintenance"],
    environment_keys: [],
    taxonomy_version: "v1",
    tags: [],
    task_count: taskCount,
    archived_at: null,
    created_at: "2026-09-30T12:00:00Z",
    updated_at: "2026-09-30T12:00:00Z",
  };
}

/** A JSON response with this status and body. */
function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

/** A server with the taxonomy, the caller's benchmarks, and `POST /forks`. */
function server({
  benchmarks = [] as unknown[],
  failForkCall,
  refusal,
  takenName,
  failBenchmarkLists = 0,
  people = [] as { user_id: string; name: string | null; role: string }[],
}: {
  benchmarks?: unknown[];
  failForkCall?: number;
  refusal?: { status: number; detail: string };
  takenName?: string;
  failBenchmarkLists?: number;
  people?: { user_id: string; name: string | null; role: string }[];
} = {}) {
  let forkCalls = 0;
  let members = 0;
  let listCalls = 0;
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.startsWith(apiUrl("/custom-benchmarks?"))) {
      listCalls += 1;
      if (listCalls <= failBenchmarkLists) return json(503, { detail: "unavailable" });
      return json(200, { items: benchmarks, total: benchmarks.length, limit: 200, offset: 0 });
    }
    if (url === apiUrl("/forks")) {
      forkCalls += 1;
      if (forkCalls === failForkCall) {
        const { status, detail } = refusal ?? {
          status: 404,
          detail: `no visible task ${taskId(30)}`,
        };
        return json(status, { detail });
      }
      const body = JSON.parse(init?.body as string) as {
        task_ids: string[];
        benchmark_id?: string;
        new_benchmark?: unknown;
      };
      const named = body.new_benchmark as { name?: string } | undefined;
      if (takenName && named?.name === takenName) {
        return json(409, { detail: "you already have a benchmark with that name" });
      }
      members += body.task_ids.length;
      return json(201, {
        forks: body.task_ids.map(forkWire),
        benchmark:
          body.benchmark_id || body.new_benchmark ? benchmarkWire(members) : null,
      });
    }
    if (url.startsWith(apiUrl("/identity/names?"))) {
      const asked = new URL(url, "http://localhost").searchParams.getAll("user_id");
      return json(200, people.filter((person) => asked.includes(person.user_id)));
    }
    return json(404, { detail: `unexpected ${url}` });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The JSON bodies of every POST /forks the dialog sent, in order. */
function forkBodies(fetchMock: ReturnType<typeof server>) {
  return fetchMock.mock.calls
    .filter(([url]) => url === apiUrl("/forks"))
    .map(([, init]) => JSON.parse(init?.body as string) as Record<string, unknown>);
}

/** Opens the dialog on these candidates, returning its close handler. */
function renderDialog(candidates: readonly ForkCandidate[]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onClose = vi.fn();
  /** Provides this test's query client to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  render(
    <ForkDialog
      devUserId="dev-contributor"
      count={candidates.length}
      resolveTasks={async () => candidates}
      onClose={onClose}
    />,
    { wrapper: Wrapper },
  );
  return { onClose };
}

it("forks one task with no benchmark and links to the fork", async () => {
  const fetchMock = server();
  const user = userEvent.setup();
  renderDialog([candidate(7)]);

  await user.click(await screen.findByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByRole("status")).toHaveTextContent("1 of 1 forked.");
  expect(forkBodies(fetchMock)).toEqual([{ task_ids: [taskId(7)] }]);
  expect(screen.getByRole("link", { name: "Open dev-contributor/task-7-fork" })).toHaveAttribute(
    "href",
    `/tasks/${taskId(7)}`,
  );
});

it("forks multiple tasks with no benchmark and links to the Tasks section", async () => {
  const fetchMock = server();
  const user = userEvent.setup();
  renderDialog([candidate(7), candidate(8)]);

  await user.click(await screen.findByRole("button", { name: "Fork 2 tasks" }));

  expect(await screen.findByRole("status")).toHaveTextContent("2 of 2 forked.");
  expect(forkBodies(fetchMock)).toEqual([{ task_ids: [taskId(7), taskId(8)] }]);
  expect(screen.getByRole("link", { name: "Open Evaluations" })).toHaveAttribute(
    "href",
    "/tasks?section=tasks&tab=forks",
  );
});

it("reads the fork's personal org as the person in the result link, with the raw org/name on hover", async () => {
  server({ people: [{ user_id: "dev-contributor", name: "Dev Contributor", role: "contributor" }] });
  const user = userEvent.setup();
  renderDialog([candidate(7)]);

  await user.click(await screen.findByRole("button", { name: "Fork 1 task" }));

  const link = await screen.findByRole("link", { name: "Open Dev Contributor/task-7-fork" });
  expect(link).toHaveAttribute("href", `/tasks/${taskId(7)}`);
  expect(link).toHaveAttribute("title", "dev-contributor/task-7-fork");
});

// Code review, PR 576: a stalled fork request held Close and Escape until fetch
// settled, which the API bridge lets run for four minutes.
it("lets a stalled fork be closed, and stops its request", async () => {
  let forkSignal: AbortSignal | undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.startsWith(apiUrl("/custom-benchmarks?"))) {
        return json(200, { items: [], total: 0, limit: 200, offset: 0 });
      }
      forkSignal = init?.signal ?? undefined;
      return new Promise<Response>(() => undefined);
    }),
  );
  const user = userEvent.setup();
  const { onClose } = renderDialog([candidate(7)]);

  await user.click(await screen.findByRole("button", { name: "Fork 1 task" }));
  await waitFor(() => expect(forkSignal).toBeDefined());
  await user.click(screen.getByRole("button", { name: "Close" }));

  expect(onClose).toHaveBeenCalled();
  cleanup();
  expect(forkSignal?.aborted).toBe(true);
});

// Found walking the UI (PR 576): StrictMode's mount, cleanup, mount aborted a
// controller made once per dialog, so every fork was cancelled before it was sent.
it("forks under StrictMode's double effect run", async () => {
  const fetchMock = server();
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <StrictMode>
      <QueryClientProvider client={client}>
        <ForkDialog
          devUserId="dev-contributor"
          count={1}
          resolveTasks={async () => [candidate(7)]}
          onClose={vi.fn()}
        />
      </QueryClientProvider>
    </StrictMode>,
  );

  await user.click(await screen.findByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByRole("status")).toHaveTextContent("1 of 1 forked.");
  expect(forkBodies(fetchMock)).toEqual([{ task_ids: [taskId(7)] }]);
  // A real fetch rejects at once on an aborted signal; the mock does not, so check it.
  const sent = fetchMock.mock.calls.find(([url]) => url === apiUrl("/forks"));
  expect((sent?.[1] as RequestInit | undefined)?.signal?.aborted).toBe(false);
});

// Code review, PR 576: aria-modal claimed a modal, but Tab left it for the page
// behind, and closing left focus on a removed element.
it("keeps Tab inside the dialog and returns focus to its opener", async () => {
  server();
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** An opener button and, while open, the dialog it opens. */
  function Harness() {
    const [open, setOpen] = useState(false);
    return (
      <QueryClientProvider client={client}>
        <button type="button" onClick={() => setOpen(true)}>
          Open fork
        </button>
        {open ? (
          <ForkDialog
            devUserId="dev-contributor"
            count={1}
            resolveTasks={async () => [candidate(7)]}
            onClose={() => setOpen(false)}
          />
        ) : null}
      </QueryClientProvider>
    );
  }
  render(<Harness />);

  const opener = screen.getByRole("button", { name: "Open fork" });
  await user.click(opener);
  const submit = await screen.findByRole("button", { name: "Fork 1 task" });
  submit.focus();
  await user.tab();
  expect(screen.getByRole("dialog").contains(document.activeElement)).toBe(true);
  screen.getByRole("button", { name: "Close" }).focus();
  await user.tab({ shift: true });
  expect(screen.getByRole("dialog").contains(document.activeElement)).toBe(true);

  await user.click(screen.getByRole("button", { name: "Close" }));
  expect(opener).toHaveFocus();
});

// Code review, PR 576: a publication holding a task twice resolves to fewer tasks
// than were selected; the heading kept the selection count.
it("titles the dialog with the resolved task count", async () => {
  server();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ForkDialog
        devUserId="dev-contributor"
        count={3}
        resolveTasks={async () => [candidate(1), candidate(2)]}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("button", { name: "Fork 2 tasks" })).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Fork 2 tasks" })).toBeInTheDocument();
});

it("creates a prefilled benchmark on the first chunk and fills it in order", async () => {
  const fetchMock = server();
  const user = userEvent.setup();
  const candidates = Array.from({ length: 60 }, (_, index) =>
    candidate(index + 1, index < 25 ? "finance_accounting" : "software_computing"),
  );
  renderDialog(candidates);

  await user.click(await screen.findByRole("radio", { name: "New benchmark" }));
  const domains = await screen.findByRole("list", { name: "Domain selections" });
  expect(within(domains).getByText(/Software & Computing/)).toBeInTheDocument();
  expect(within(domains).getByText(/primary/)).toBeInTheDocument();
  await user.type(screen.getByRole("textbox", { name: "name" }), "Tuning set");
  await user.click(screen.getByRole("button", { name: "Fork 60 tasks" }));

  expect(await screen.findByRole("status")).toHaveTextContent("60 of 60 forked.");
  const bodies = forkBodies(fetchMock);
  expect(bodies.map((body) => (body.task_ids as string[]).length)).toEqual([25, 25, 10]);
  expect(bodies[0]).toMatchObject({
    new_benchmark: {
      name: "Tuning set",
      domain_keys: ["software_computing"],
      capability_keys: ["coding_software_maintenance"],
    },
  });
  expect(bodies[1]).toEqual({
    task_ids: candidates.slice(25, 50).map((task) => task.id),
    benchmark_id: BENCHMARK_ID,
  });
  expect(bodies[2]).toMatchObject({ benchmark_id: BENCHMARK_ID });
  expect(screen.getByRole("link", { name: "Open Tuning set" })).toHaveAttribute(
    "href",
    `/benchmarks/custom/${BENCHMARK_ID}`,
  );
});

// Code review, PR 576: a chosen benchmark archived meanwhile was refused, the list
// refreshed without it, and the form stayed ready to send the same refusal again.
it.each(["archived", "published"])("holds the fork once the chosen benchmark is %s", async (state) => {
  let lists = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.startsWith(apiUrl("/custom-benchmarks?"))) {
        lists += 1;
        const items = lists === 1
          ? [benchmarkWire(0)]
          : state === "archived"
            ? []
            : [{ ...benchmarkWire(0), visibility: "public", published_at: "2026-10-01T12:00:00Z", locked: false }];
        return json(200, { items, total: items.length, limit: 200, offset: 0 });
      }
      return json(409, { detail: `this benchmark is ${state}` });
    }),
  );
  const user = userEvent.setup();
  renderDialog([candidate(1)]);

  await user.click(await screen.findByRole("radio", { name: "Add to one of my benchmarks" }));
  await user.selectOptions(
    await screen.findByRole("combobox", { name: "Benchmark" }),
    BENCHMARK_ID,
  );
  await user.click(screen.getByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByText(`this benchmark is ${state}`)).toBeInTheDocument();
  await waitFor(() => expect(lists).toBeGreaterThan(1));
  await waitFor(() => expect(screen.getByRole("button", { name: "Fork 1 task" })).toBeDisabled());
});

it("lets the user redirect only the remaining tasks after publication between chunks", async () => {
  const benchmarks = [{ ...benchmarkWire(0), published_at: null as string | null, locked: false }];
  const fetchMock = server({ benchmarks });
  const answer = fetchMock.getMockImplementation()!;
  let calls = 0;
  fetchMock.mockImplementation(async (url, init) => {
    if (url === apiUrl("/forks") && ++calls === 2) {
      benchmarks[0] = {
        ...benchmarkWire(25),
        visibility: "public",
        published_at: "2026-10-01T12:00:00Z",
        locked: false,
      };
      return json(409, { detail: "This benchmark is published. Choose a private benchmark." });
    }
    return answer(url, init);
  });
  const user = userEvent.setup();
  renderDialog(Array.from({ length: 26 }, (_, index) => candidate(index + 1)));
  await user.click(await screen.findByRole("radio", { name: "Add to one of my benchmarks" }));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Benchmark" }), BENCHMARK_ID);
  await user.click(screen.getByRole("button", { name: "Fork 26 tasks" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("This benchmark is published");
  expect(screen.getByRole("status")).toHaveTextContent("25 of 26 forked.");
  const redirect = await screen.findByRole("button", { name: "Choose another destination" });
  await waitFor(() => expect(screen.queryByRole("button", { name: "Retry remaining" })).toBeNull());
  await user.click(redirect);
  await user.click(screen.getByRole("radio", { name: "Fork only" }));
  await user.click(screen.getByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByRole("status")).toHaveTextContent("1 of 1 forked.");
  expect(forkBodies(fetchMock).slice(1)).toEqual([
    { task_ids: [taskId(26)], benchmark_id: BENCHMARK_ID },
    { task_ids: [taskId(26)] },
  ]);
});

it("stops on a failed chunk, names the task, and retries the rest", async () => {
  const fetchMock = server({ benchmarks: [benchmarkWire(0)], failForkCall: 2 });
  const user = userEvent.setup();
  const candidates = Array.from({ length: 60 }, (_, index) => candidate(index + 1));
  renderDialog(candidates);

  await user.click(await screen.findByRole("radio", { name: "Add to one of my benchmarks" }));
  await user.selectOptions(
    await screen.findByRole("combobox", { name: "Benchmark" }),
    BENCHMARK_ID,
  );
  await user.click(screen.getByRole("button", { name: "Fork 60 tasks" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    `Could not fork acme/task-30: no visible task ${taskId(30)}`,
  );
  expect(screen.getByRole("status")).toHaveTextContent("25 of 60 forked.");
  expect(forkBodies(fetchMock)).toHaveLength(2);
  expect(screen.getByRole("link", { name: "Open Tuning set" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Retry remaining" }));

  expect(await screen.findByText("60 of 60 forked.")).toBeInTheDocument();
  const retried = forkBodies(fetchMock).slice(2);
  expect(retried.map((body) => (body.task_ids as string[])[0])).toEqual([
    taskId(26),
    taskId(51),
  ]);
  for (const body of retried) expect(body).toMatchObject({ benchmark_id: BENCHMARK_ID });
});

it("reads a failed task's personal org as the person, with the raw org/name on hover", async () => {
  server({
    benchmarks: [benchmarkWire(0)],
    failForkCall: 2,
    people: [{ user_id: "dev-contributor", name: "Dev Contributor", role: "contributor" }],
  });
  const user = userEvent.setup();
  renderDialog(Array.from({ length: 60 }, (_, index) => ({ ...candidate(index + 1), org: "dev-contributor" })));

  await user.click(await screen.findByRole("radio", { name: "Add to one of my benchmarks" }));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Benchmark" }), BENCHMARK_ID);
  await user.click(screen.getByRole("button", { name: "Fork 60 tasks" }));

  const person = await within(await screen.findByRole("alert")).findByText("Dev Contributor");
  expect(person.closest("[title]")).toHaveAttribute("title", "dev-contributor/task-30");
});

it("will not create a benchmark without a primary domain", async () => {
  server();
  const user = userEvent.setup();
  renderDialog([candidate(1, null)]);

  await user.click(await screen.findByRole("radio", { name: "New benchmark" }));
  await user.type(await screen.findByRole("textbox", { name: "name" }), "Empty");
  await screen.findByRole("list", { name: "Domain selections" });

  expect(screen.getByRole("button", { name: "Fork 1 task" })).toBeDisabled();
  await user.selectOptions(screen.getByRole("combobox", { name: "Add domain" }), "finance_accounting");
  await user.selectOptions(
    screen.getByRole("combobox", { name: "Add capability" }),
    "coding_software_maintenance",
  );
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Fork 1 task" })).toBeEnabled(),
  );
});

it("offers no retry when a chunk's outcome is unknown", async () => {
  const fetchMock = server();
  const answer = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) =>
    url === apiUrl("/forks") ? Promise.reject(new TypeError("Failed to fetch")) : answer(url, init),
  );
  const user = userEvent.setup();
  renderDialog([candidate(1)]);

  await user.click(await screen.findByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The server may have forked these tasks",
  );
  expect(screen.queryByRole("button", { name: "Retry remaining" })).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open Evaluations" })).toHaveAttribute(
    "href",
    "/tasks?section=tasks&tab=forks",
  );
});

it("returns to the form, fields kept, when the server refuses the new benchmark", async () => {
  server({ takenName: "Taken" });
  const user = userEvent.setup();
  renderDialog([candidate(7)]);

  await user.click(await screen.findByRole("radio", { name: "New benchmark" }));
  await user.type(await screen.findByRole("textbox", { name: "name" }), "Taken");
  await screen.findByRole("list", { name: "Domain selections" });
  await user.click(screen.getByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "you already have a benchmark with that name",
  );
  const name = screen.getByRole("textbox", { name: "name" });
  expect(name).toHaveValue("Taken");
  await user.clear(name);
  await user.type(name, "Fresh");
  await user.click(screen.getByRole("button", { name: "Fork 1 task" }));
  expect(await screen.findByRole("status")).toHaveTextContent("1 of 1 forked.");
});

// Code review, PR 576: a failed list read as "none yet", inviting a duplicate.
it("says the benchmark list failed instead of none yet, and retries it", async () => {
  server({ benchmarks: [benchmarkWire(0)], failBenchmarkLists: 1 });
  const user = userEvent.setup();
  renderDialog([candidate(1)]);

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Could not load your benchmarks",
  );
  expect(screen.queryByText("(none yet)")).toBeNull();
  expect(screen.getByRole("radio", { name: /Add to one of my benchmarks/ })).toBeDisabled();

  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() =>
    expect(screen.getByRole("radio", { name: /Add to one of my benchmarks/ })).toBeEnabled(),
  );
});

// Code review, PR 576: closing the dialog left a 12k-task resolution paging on.
it("aborts the task resolution when the dialog closes", async () => {
  server();
  let received: AbortSignal | undefined;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <ForkDialog
        devUserId="dev-contributor"
        count={12000}
        resolveTasks={(signal) => {
          received = signal;
          return new Promise(() => {});
        }}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(received).toBeDefined());
  expect(received?.aborted).toBe(false);

  view.unmount();
  expect(received?.aborted).toBe(true);
});

it.each([true, false])("never offers a published benchmark (locked=%s)", async (locked) => {
  server({
    benchmarks: [
      benchmarkWire(0),
      {
        ...benchmarkWire(0, "Published set"),
        benchmark_id: "5d0c1e2f-0000-4000-8000-00000000beef",
        visibility: "public",
        published_at: "2026-09-30T12:00:00Z",
        locked,
      },
    ],
  });
  const user = userEvent.setup();
  renderDialog([candidate(1)]);

  await user.click(await screen.findByRole("radio", { name: "Add to one of my benchmarks" }));
  const offered = within(await screen.findByRole("combobox", { name: "Benchmark" }))
    .getAllByRole("option")
    .map((option) => option.textContent ?? "");
  expect(offered.some((name) => name.includes("Tuning set"))).toBe(true);
  expect(offered.some((name) => name.includes("Published set"))).toBe(false);
});

it("keeps the new benchmark's fields and shows the server's reason when the first fork is refused for billing", async () => {
  const fetchMock = server({ failForkCall: 1, refusal: { status: 402, detail: REMEDY } });
  const user = userEvent.setup();
  renderDialog([candidate(7)]);

  await user.click(await screen.findByRole("radio", { name: "New benchmark" }));
  await user.type(await screen.findByRole("textbox", { name: "name" }), "Fresh set");
  await screen.findByRole("list", { name: "Domain selections" });
  await user.click(screen.getByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(REMEDY);
  expect(screen.getByRole("textbox", { name: "name" })).toHaveValue("Fresh set");
  await user.click(screen.getByRole("button", { name: "Fork 1 task" }));

  expect(await screen.findByRole("status")).toHaveTextContent("1 of 1 forked.");
  const [refused, retried] = forkBodies(fetchMock);
  expect(refused).toMatchObject({ new_benchmark: { name: "Fresh set" } });
  expect(retried).toEqual(refused);
});

it("keeps the first chunk and its benchmark when a later chunk is refused for billing", async () => {
  const fetchMock = server({
    benchmarks: [benchmarkWire(0)],
    failForkCall: 2,
    refusal: { status: 402, detail: REMEDY },
  });
  const user = userEvent.setup();
  const candidates = Array.from({ length: 60 }, (_, index) => candidate(index + 1));
  renderDialog(candidates);

  await user.click(await screen.findByRole("radio", { name: "New benchmark" }));
  await user.type(await screen.findByRole("textbox", { name: "name" }), "Tuning set");
  await screen.findByRole("list", { name: "Domain selections" });
  await user.click(screen.getByRole("button", { name: "Fork 60 tasks" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(REMEDY);
  expect(screen.getByRole("status")).toHaveTextContent("25 of 60 forked.");
  expect(screen.getByRole("link", { name: "Open Tuning set" })).toHaveAttribute(
    "href",
    `/benchmarks/custom/${BENCHMARK_ID}`,
  );

  await user.click(await screen.findByRole("button", { name: "Retry remaining" }));

  expect(await screen.findByText("60 of 60 forked.")).toBeInTheDocument();
  const bodies = forkBodies(fetchMock);
  expect(bodies[0]).toHaveProperty("new_benchmark");
  expect(bodies.slice(1).map((body) => (body.task_ids as string[])[0])).toEqual([
    taskId(26),
    taskId(26),
    taskId(51),
  ]);
  for (const body of bodies.slice(1)) {
    expect(body).toMatchObject({ benchmark_id: BENCHMARK_ID });
    expect(body).not.toHaveProperty("new_benchmark");
  }
});
