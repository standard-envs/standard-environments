import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { TrialTrace } from "@/data/trial-stream";

import {
  OutputLinkBoundary,
  TrialOutputs,
  listsOutputs,
  resolveOutputHref,
} from "./trial-outputs";

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const ARCHIVE = "artifacts/tmp/apex_final.tar.gz";
const ROWS: readonly TrialTrace[] = [
  {
    name: ARCHIVE,
    kind: "output-archive",
    mediaType: "application/gzip",
    sizeBytes: 62_000_000,
    modifiedAt: "2026-08-27T10:00:00Z",
    truncated: false,
    members: [
      { name: "app/report.pdf", mediaType: "application/pdf", sizeBytes: 2400 },
      { name: "app/answer.md", mediaType: "text/markdown", sizeBytes: 1440 },
    ],
  },
];

afterEach(() => {
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", window.location.pathname);
});

it("resolves a unique relative final-answer link to its retained output", () => {
  expect(resolveOutputHref("answer.md", ROWS)).toMatch(/^#output-/);
  expect(resolveOutputHref("/app/answer.md", ROWS)).toMatch(/^#output-/);
  expect(resolveOutputHref("https://example.com/answer.md", ROWS)).toBe(
    "https://example.com/answer.md",
  );
});

it("keeps a large output catalog collapsed until requested", async () => {
  const queryClient = new QueryClient();
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={queryClient}>
      <TrialOutputs trialId={TRIAL} devUserId="dev-contributor" rows={ROWS} />
    </QueryClientProvider>,
  );

  expect(screen.queryByRole("button", { name: "app/answer.md" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
  const section = screen.getByRole("heading", { name: "outputs" }).closest("section");
  expect(section).not.toBeNull();
  expect(
    within(section!).getAllByText(/^app\//).map((node) => node.textContent),
  ).toEqual(["app/answer.md", "app/report.pdf"]);
});

it("lists outputs, renders Markdown inline, and leaves every member downloadable", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      expect(new URL(url, "http://test").searchParams.get("member")).toBe("app/answer.md");
      return new Response(
        JSON.stringify({
          name: "app/answer.md",
          media_type: "text/markdown",
          size_bytes: 1440,
          truncated: true,
          text: "# Retained answer\n\nA readable result.",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={queryClient}>
      <OutputLinkBoundary rows={ROWS}>
        <a href="/app/answer.md">trajectory answer.md</a>
        <TrialOutputs trialId={TRIAL} devUserId="dev-contributor" rows={ROWS} />
      </OutputLinkBoundary>
    </QueryClientProvider>,
  );

  expect(screen.getByRole("heading", { name: "outputs" })).toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: "trajectory answer.md" }));
  expect(screen.getAllByRole("button", { name: "download" })).toHaveLength(1);
  expect(screen.queryByText("app/report.pdf")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /show 2 outputs/i })).toBeInTheDocument();
  expect(
    await screen.findByRole("heading", { name: "Retained answer" }),
  ).toBeInTheDocument();
  expect(screen.getByText(/showing the first 4 MB/i)).toBeInTheDocument();
});

it("surfaces a direct manifest file alongside archived outputs", async () => {
  const direct: readonly TrialTrace[] = [
    {
      name: "artifacts/final.md",
      kind: "output-file",
      mediaType: "text/markdown",
      sizeBytes: 800,
      modifiedAt: "2026-08-27T10:00:00Z",
      truncated: false,
      members: [],
    },
  ];
  const queryClient = new QueryClient();
  const user = userEvent.setup();

  render(
    <QueryClientProvider client={queryClient}>
      <TrialOutputs trialId={TRIAL} devUserId="dev-contributor" rows={direct} />
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: /show 1 output/i }));
  expect(screen.getByRole("button", { name: "artifacts/final.md" })).toBeInTheDocument();
  expect(resolveOutputHref("final.md", direct)).toMatch(/^#output-/);
});

it("opens a plain-text or JSON output inline, and leaves a binary one download-only", async () => {
  // As `/trials/{id}/artifacts` lists a PinchBench run's outputs (trial e3e9887a).
  const direct: readonly TrialTrace[] = [
    {
      name: "artifacts/workspace/humanized_blog.txt",
      kind: "output-file",
      mediaType: "text/plain",
      sizeBytes: 3954,
      modifiedAt: null,
      truncated: false,
      members: [],
    },
    {
      name: "artifacts/logs/agent/trajectory.json",
      kind: "output-file",
      mediaType: "application/json",
      sizeBytes: 69316,
      modifiedAt: null,
      truncated: false,
      members: [],
    },
    {
      name: "artifacts/workspace/chart.png",
      kind: "output-file",
      mediaType: "image/png",
      sizeBytes: 900,
      modifiedAt: null,
      truncated: false,
      members: [],
    },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const json = String(url).includes("trajectory.json");
      return new Response(
        JSON.stringify({
          name: json
            ? "artifacts/logs/agent/trajectory.json"
            : "artifacts/workspace/humanized_blog.txt",
          kind: "output-file",
          media_type: json ? "application/json" : "text/plain",
          size_bytes: 40,
          modified_at: null,
          truncated: false,
          members: [],
          text: json ? '{"steps":[1]}' : "Look, productivity is personal.",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }),
  );
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <TrialOutputs trialId={TRIAL} devUserId="dev-admin" rows={direct} />
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: /show 3 outputs/i }));
  expect(screen.queryByRole("button", { name: "artifacts/workspace/chart.png" })).toBeNull();
  await user.click(
    screen.getByRole("button", { name: "artifacts/workspace/humanized_blog.txt" }),
  );
  expect(await screen.findByText("Look, productivity is personal.")).toBeInTheDocument();
  await user.click(
    screen.getByRole("button", { name: "artifacts/logs/agent/trajectory.json" }),
  );
  // JSON is indented for reading, as the run folder shows it.
  expect(await screen.findByText(/"steps": \[\s+1\s+\]/)).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "download" })).toHaveLength(3);
});

it("opens a linked plain-text output from its hash, as it opens a linked Markdown one", async () => {
  const direct: readonly TrialTrace[] = [
    {
      name: "artifacts/workspace/humanized_blog.txt",
      kind: "output-file",
      mediaType: "text/plain",
      sizeBytes: 3954,
      modifiedAt: null,
      truncated: false,
      members: [],
    },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      new Response(
        JSON.stringify({
          name: "artifacts/workspace/humanized_blog.txt",
          kind: "output-file",
          media_type: "text/plain",
          size_bytes: 40,
          modified_at: null,
          truncated: false,
          members: [],
          text: "Look, productivity is personal.",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    ),
  );
  // The hash `resolveOutputHref` navigates to for a transcript link to this file.
  window.location.hash = resolveOutputHref("humanized_blog.txt", direct);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <TrialOutputs trialId={TRIAL} devUserId="dev-admin" rows={direct} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("Look, productivity is personal.")).toBeInTheDocument();
});

it("gives outputs whose names differ only in punctuation their own link", () => {
  const rows = ["a.b.txt", "a-b.txt"].map((name) => ({
    kind: "output-file",
    name,
    mediaType: "text/plain",
    sizeBytes: 1,
  })) as unknown as TrialTrace[];
  const dotted = resolveOutputHref("a.b.txt", rows);
  const dashed = resolveOutputHref("a-b.txt", rows);
  expect(dotted).toMatch(/^#output-/);
  expect(dashed).toMatch(/^#output-/);
  expect(dotted).not.toBe(dashed);
});

it("gives outputs whose names differ only in punctuation their own links", () => {
  const output = (name: string): TrialTrace => ({
    name,
    kind: "output-file",
    mediaType: "text/plain",
    sizeBytes: 10,
    modifiedAt: null,
    truncated: false,
    members: [],
  });
  const rows = [output("artifacts/a.b.txt"), output("artifacts/a-b.txt")];

  const dotted = resolveOutputHref("a.b.txt", rows);
  const dashed = resolveOutputHref("a-b.txt", rows);

  expect(dotted).toMatch(/^#output-/);
  expect(dashed).toMatch(/^#output-/);
  expect(dotted).not.toBe(dashed);
});


it("names what it will not serve, with nothing to open or download", async () => {
  const fetched = vi.fn();
  vi.stubGlobal("fetch", fetched);
  const rows: readonly TrialTrace[] = [
    {
      ...ROWS[0]!,
      members: [
        { name: "app/report.pdf", mediaType: "application/pdf", sizeBytes: 2400 },
        { name: "app/big.log", mediaType: "text/plain", sizeBytes: 40_000_000, downloadable: false },
      ],
    },
    { ...ROWS[0]!, name: "artifacts/oversized.tar.gz", members: [], downloadable: false },
    { ...ROWS[0]!, name: "artifacts/huge.csv", kind: "output-file", mediaType: "text/csv", members: [], downloadable: false },
  ];
  window.history.replaceState(null, "", `#${resolveOutputHref("app/big.log", rows).slice(1)}`);
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrialOutputs trialId={TRIAL} devUserId="dev-contributor" rows={rows} />
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: /show 4 outputs/i }));
  for (const name of ["app/big.log", "artifacts/oversized.tar.gz", "artifacts/huge.csv"]) {
    expect(screen.getByText(name)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  }
  expect(screen.getAllByText("no download here")).toHaveLength(3);
  expect(screen.queryByText("not served")).not.toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "download" })).toHaveLength(1);
  expect(fetched).not.toHaveBeenCalled();
});

it("downloads a text output too large to preview, without opening or requesting it", async () => {
  const fetched = vi.fn();
  vi.stubGlobal("fetch", fetched);
  const rows: readonly TrialTrace[] = [
    { ...ROWS[0]!, name: "artifacts/big.log", kind: "output-file", mediaType: "text/plain", sizeBytes: 40_000_000, members: [], previewable: false },
  ];
  window.history.replaceState(null, "", `#${resolveOutputHref("big.log", rows).slice(1)}`);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrialOutputs trialId={TRIAL} devUserId="dev-contributor" rows={rows} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("artifacts/big.log")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "artifacts/big.log" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "download" })).toBeInTheDocument();
  expect(screen.queryByText("no download here")).not.toBeInTheDocument();
  expect(fetched).not.toHaveBeenCalled();
});

it("shows the output a link names in a collapsed list, served or download-only", async () => {
  const fetched = vi.fn();
  vi.stubGlobal("fetch", fetched);
  const scrolled: string[] = [];
  Element.prototype.scrollIntoView = function (this: Element) { scrolled.push(this.textContent ?? ""); };
  const rows: readonly TrialTrace[] = [
    {
      ...ROWS[0]!,
      members: [
        { name: "app/report.pdf", mediaType: "application/pdf", sizeBytes: 2400 },
        { name: "app/big.log", mediaType: "text/plain", sizeBytes: 40_000_000, downloadable: false },
      ],
    },
  ];
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <OutputLinkBoundary rows={rows}>
        <a href="app/big.log">the log</a>
        <a href="app/report.pdf">the report</a>
        <TrialOutputs trialId={TRIAL} devUserId="dev-contributor" rows={rows} />
      </OutputLinkBoundary>
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("link", { name: "the log" }));
  expect(await screen.findByText("app/big.log")).toBeInTheDocument();
  expect(screen.getByText("no download here")).toBeInTheDocument();
  expect(screen.queryByText("app/report.pdf")).not.toBeInTheDocument();
  await waitFor(() => expect(scrolled.at(-1)).toContain("app/big.log"));

  await user.click(screen.getByRole("link", { name: "the report" }));
  expect(await screen.findByText("app/report.pdf")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "download" })).toBeInTheDocument();
  await waitFor(() => expect(scrolled.at(-1)).toContain("app/report.pdf"));
  expect(fetched).not.toHaveBeenCalled();
});

it("counts an unserved archive as an output, and an archive with no member as none", () => {
  expect(listsOutputs([{ ...ROWS[0]!, members: [], downloadable: false }])).toBe(true);
  expect(listsOutputs([{ ...ROWS[0]!, members: [] }])).toBe(false);
});

it("shows the HTTP 402 remedy when an output download is refused and keeps failed for other errors", async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: remedy }), {
          status: 402,
          headers: { "content-type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(new Response("boom", { status: 500 })),
  );
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TrialOutputs trialId={TRIAL} devUserId="dev-contributor" rows={ROWS} />
    </QueryClientProvider>,
  );

  await user.click(screen.getByRole("button", { name: /show 2 outputs/i }));
  const buttons = screen.getAllByRole("button", { name: "download" });
  await user.click(buttons[0]!);
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);
  expect(buttons[0]).toBeEnabled();

  await user.click(buttons[1]!);
  expect(await screen.findByRole("button", { name: "failed" })).toBeVisible();
});
