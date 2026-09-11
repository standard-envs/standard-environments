import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import * as api from "@/data/agent-catalog-client";

import AgentsPage from "./page";

const ARCHIPELAGO: api.AgentCatalogEntry = {
  id: "archipelago-loop",
  name: "Archipelago Loop",
  family: "archipelago",
  origin: "benchmark_native",
  description:
    "Direct Harbor loop policy with bounded turns and usage accounting; it uses Harbor shell execution when task MCP is absent, or a nonempty task-provided stdio MCP catalog when configured.",
  upstreamUrl: "https://github.com/Mercor-Intelligence/archipelago",
  upstreamRevision: "5782671c5bfefb154fd13210b21705feb29e38f0",
  sourcePaths: ["agents/runner/agents/loop_agent/main.py"],
  license: "Apache-2.0",
  benchmarkIds: ["apex-agents"],
  status: "adapting",
  blockers: [
    "Direct registry admission and bounded real-model/GUI qualification remain pending.",
  ],
  runtimeRequirements: [
    "Harbor BaseAgent direct policy",
    "Harbor shell execution when task MCP is absent, or a nonempty task-provided stdio MCP catalog",
    "Configured model route",
  ],
  docsPath: "okf/agents/README.md",
  evidence: [
    "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py",
  ],
  variants: [],
};

const CODEX: api.AgentCatalogEntry = {
  ...ARCHIPELAGO,
  id: "codex",
  name: "codex",
  family: "harbor",
  origin: "harbor_native",
  description:
    "Built into the pinned Harbor runtime. Launch availability depends on the caller's credentials and retained routing evidence.",
  upstreamUrl: "https://github.com/davidbzyk/harbor-patches",
  upstreamRevision: "104d81c8e098c5604a10f609503c6536d19f7516",
  sourcePaths: [],
  license: "See upstream agent and dependency licenses",
  status: "discovered",
  blockers: [],
  benchmarkIds: [],
  runtimeRequirements: ["Pinned Harbor runtime"],
  evidence: [],
  docsPath: "okf/architectures/harbor-harness-matrix.md",
};

const KRAMABENCH: api.AgentCatalogEntry = {
  ...ARCHIPELAGO,
  id: "kramabench-smolagents",
  name: "KramaBench Smolagents Variants",
  family: "kramabench",
  description:
    "Benchmark-specific DeepResearch, Reflexion and PDT agents extending a bundled Smolagents implementation.",
  upstreamUrl: "https://github.com/mitdbg/Kramabench",
  upstreamRevision: "b2e0d77540263f8b6119f977fe79a8c4386b5a02",
  sourcePaths: [
    "systems/smolagents/deepresearch.py",
    "systems/smolagents/reflexion.py",
    "systems/smolagents/pdt.py",
  ],
  license: "Unresolved: no root code license in inspected archive",
  benchmarkIds: ["kramabench"],
  status: "blocked",
  blockers: [
    "Code reuse terms remain unresolved; data license metadata does not establish a code license.",
    "Each variant requires a separate behavior-preserving adapter and trial evidence.",
  ],
  runtimeRequirements: [
    "KramaBench Python runtime and bundled Smolagents",
    "Sandboxed generated-code execution",
    "Benchmark datasets and model routes",
  ],
  evidence: [
    "https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/smolagents/deepresearch.py",
    "https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/smolagents/reflexion.py",
    "https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/smolagents/pdt.py",
  ],
  variants: ["DeepResearch", "Reflexion", "PDT"],
};

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AgentsPage />
    </QueryClientProvider>,
  );
}

describe("AgentsCatalog", () => {
  it("renders provenance and blockers without offering unvalidated harnesses for launch", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({
      schemaVersion: 1,
      items: [ARCHIPELAGO, KRAMABENCH, CODEX],
    });
    renderPage();

    expect(
      await screen.findByRole("heading", { name: "Archipelago Loop" }),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Direct registry admission and bounded real-model/GUI qualification remain pending.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Harbor integration evidence is still in progress. Check task launch for availability with your credentials and model route.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /launch/i }),
    ).not.toBeInTheDocument();

    await userEvent.click(
      screen.getAllByText("Source and integration details", {
        selector: "summary",
        exact: false,
      })[0],
    );
    expect(screen.getByText(ARCHIPELAGO.upstreamRevision!)).toBeVisible();
    expect(screen.getAllByText("Requirements")[0]).toBeVisible();
    expect(screen.getByText("Harbor BaseAgent direct policy")).toBeVisible();
    expect(screen.getByText("Apache-2.0", { exact: false })).toBeVisible();
    expect(screen.getAllByText("okf/agents/README.md")[0]).toBeVisible();
    expect(
      screen.getByRole("link", {
        name: /Upstream repository for Archipelago Loop/,
      }),
    ).toHaveAttribute("href", ARCHIPELAGO.upstreamUrl);

    await userEvent.click(
      screen.getAllByText("Source and integration details", {
        selector: "summary",
        exact: false,
      })[1],
    );
    expect(screen.getByText("DeepResearch")).toBeVisible();
    expect(screen.getByText("Reflexion")).toBeVisible();
    expect(screen.getByText("PDT")).toBeVisible();
  });

  it("combines text, origin, status and family filters, and clears an empty result", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({
      schemaVersion: 1,
      items: [ARCHIPELAGO, CODEX],
    });
    renderPage();
    await screen.findByRole("heading", { name: "codex" });

    await userEvent.type(
      screen.getByRole("searchbox", { name: "Search agents" }),
      "APEX",
    );
    expect(
      screen.getByRole("heading", { name: "Archipelago Loop" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "codex" }),
    ).not.toBeInTheDocument();
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Origin" }),
      "benchmark_native",
    );
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Family" }),
      "archipelago",
    );
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Integration status" }),
      "blocked",
    );
    expect(
      screen.getByText(/No harnesses match these filters/),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(screen.getByRole("heading", { name: "codex" })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Archipelago Loop" }),
    ).toBeInTheDocument();
  });

  it("shows loading and an empty catalog distinctly", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({
      schemaVersion: 1,
      items: [],
    });
    renderPage();

    expect(screen.getByRole("status")).toHaveTextContent(
      "Loading agents and harnesses",
    );
    expect(
      await screen.findByText("No agents have been cataloged yet."),
    ).toBeInTheDocument();
  });

  it("retries catalog errors", async () => {
    const fetcher = vi
      .spyOn(api, "fetchAgentCatalog")
      .mockRejectedValueOnce(new Error("Not authorized"))
      .mockResolvedValue({ schemaVersion: 1, items: [CODEX] });
    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent("Not authorized");
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      await screen.findByRole("heading", { name: "codex" }),
    ).toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("does not turn non-web source URLs into links", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({
      schemaVersion: 1,
      items: [
        {
          ...ARCHIPELAGO,
          upstreamUrl: "javascript:alert(1)",
          status: "blocked",
        },
      ],
    });
    renderPage();

    await screen.findByRole("heading", { name: "Archipelago Loop" });
    expect(
      screen.queryByRole("link", { name: /Upstream repository/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Integration is blocked. See the reasons below."),
    ).toBeInTheDocument();
  });
});
