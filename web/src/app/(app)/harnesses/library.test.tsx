import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { HarnessLibrary } from "./library";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "owner" } }),
}));
vi.mock("@/data/agent-catalog-hooks", () => ({
  useAgentCatalog: () => ({
    data: {
      items: [
        {
          id: "codex",
          name: "Codex",
          family: "harbor",
          origin: "harbor_native",
          description: "Native coding harness",
        },
        {
          id: "archipelago-loop",
          name: "Archipelago Loop",
          family: "archipelago",
          origin: "benchmark_native",
          description: "Loop implementation",
        },
      ],
    },
  }),
}));
vi.mock("@/data/repo-sources-client", () => ({
  fetchRepoSources: async () => [],
}));
vi.mock("@/data/harness-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/harness-client")>(),
  harnessRequest: async () => [
    {
      version_id: "version-one",
      name: "my-codex",
      digest: "sha256:abc",
      created_at: "2026-10-14T12:00:00Z",
    },
  ],
}));

/** Render a fresh cache so private and catalog states stay independent. */
function renderLibrary() {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <HarnessLibrary />
    </QueryClientProvider>,
  );
}

it("searches a compact harness library and links to source files", async () => {
  renderLibrary();
  expect(screen.getByRole("heading", { name: "Harnesses" })).toBeVisible();
  await userEvent.type(
    screen.getByRole("searchbox", { name: "Search harnesses" }),
    "archipelago",
  );
  expect(
    screen.getByRole("link", { name: /Archipelago Loop/ }),
  ).toHaveAttribute("href", "/harnesses/archipelago-loop");
  expect(
    screen.queryByRole("heading", { name: "Codex" }),
  ).not.toBeInTheDocument();
});

it("makes uploaded private versions browsable and downloadable", async () => {
  renderLibrary();
  await userEvent.click(screen.getByRole("button", { name: "My harnesses" }));
  expect(await screen.findByRole("link", { name: "my-codex" })).toHaveAttribute(
    "href",
    "/harnesses/versions/version-one",
  );
  expect(
    screen.getByRole("link", { name: "Download version" }),
  ).toHaveAttribute("href", "/api/ge/harnesses/versions/version-one/archive");
  expect(screen.getByRole("button", { name: "Import version" })).toBeDisabled();
});
