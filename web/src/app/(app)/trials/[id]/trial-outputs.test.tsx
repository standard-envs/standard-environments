import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { TrialTrace } from "@/data/trial-stream";

import {
  OutputLinkBoundary,
  TrialOutputs,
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
