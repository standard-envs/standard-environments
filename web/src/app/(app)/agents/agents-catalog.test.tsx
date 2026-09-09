import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import * as api from "@/data/agent-catalog-client";

import AgentsPage from "./page";

const ARCHIPELAGO: api.AgentCatalogEntry = {
  id: "archipelago/loop", name: "Archipelago Loop", family: "Archipelago",
  origin: "benchmark_native", description: "MCP tool loop used by the benchmark.",
  upstreamUrl: "https://github.com/Mercor-Intelligence/archipelago", upstreamRevision: "reviewed-commit",
  sourcePaths: ["agents/runner/agents/loop.py"], license: "MIT", benchmarkIds: ["apex-agents"],
  status: "adapting", blockers: ["Runtime proof pending"], runtimeRequirements: ["MCP endpoints"],
  docsPath: "okf/agents/archipelago.md", evidence: [], variants: [],
};
const CODEX: api.AgentCatalogEntry = {
  ...ARCHIPELAGO, id: "codex", name: "Codex", family: "Harbor", origin: "harbor_native",
  status: "discovered", blockers: [], benchmarkIds: [],
};
const MULTI_VARIANT = { ...ARCHIPELAGO, variants: ["DeepResearch", "Reflexion", "PDT"] };

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(<QueryClientProvider client={client}><AgentsPage /></QueryClientProvider>);
}

describe("AgentsCatalog", () => {
  it("renders provenance and blockers without offering unvalidated harnesses for launch", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({ schemaVersion: 1, items: [MULTI_VARIANT, CODEX] });
    renderPage();

    expect(await screen.findByRole("heading", { name: "Archipelago Loop" })).toBeInTheDocument();
    expect(screen.getByText("Runtime proof pending")).toBeInTheDocument();
    expect(screen.getByText("Harbor integration is in progress. This harness is not ready to launch.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /launch/i })).not.toBeInTheDocument();
    await userEvent.click(screen.getAllByText("Source and integration details", { selector: "summary", exact: false })[0]);
    expect(screen.getAllByText("reviewed-commit")[0]).toBeVisible();
    expect(screen.getByText("DeepResearch")).toBeVisible();
    expect(screen.getByText("Reflexion")).toBeVisible();
    expect(screen.getByText("PDT")).toBeVisible();
    expect(screen.getByRole("link", { name: /Upstream repository for Archipelago Loop/ })).toHaveAttribute("href", ARCHIPELAGO.upstreamUrl);
  });

  it("combines text, origin, status and family filters, and clears an empty result", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({ schemaVersion: 1, items: [ARCHIPELAGO, CODEX] });
    renderPage();
    await screen.findByRole("heading", { name: "Codex" });
    await userEvent.type(screen.getByRole("searchbox", { name: "Search agents" }), "APEX");
    expect(screen.getByRole("heading", { name: "Archipelago Loop" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Codex" })).not.toBeInTheDocument();
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Origin" }), "benchmark_native");
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Family" }), "Archipelago");
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Integration status" }), "blocked");
    expect(screen.getByText(/No harnesses match these filters/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(screen.getByRole("heading", { name: "Codex" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Archipelago Loop" })).toBeInTheDocument();
  });

  it("shows loading and an empty catalog distinctly", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({ schemaVersion: 1, items: [] });
    renderPage();
    expect(screen.getByRole("status")).toHaveTextContent("Loading agents and harnesses");
    expect(await screen.findByText("No agents have been cataloged yet.")).toBeInTheDocument();
  });

  it("retries catalog errors", async () => {
    const fetcher = vi.spyOn(api, "fetchAgentCatalog").mockRejectedValueOnce(new Error("Not authorized"))
      .mockResolvedValue({ schemaVersion: 1, items: [CODEX] });
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Not authorized");
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("heading", { name: "Codex" })).toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("does not turn non-web source URLs into links", async () => {
    vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue({ schemaVersion: 1, items: [
      { ...ARCHIPELAGO, upstreamUrl: "javascript:alert(1)", status: "blocked" },
    ] });
    renderPage();
    await screen.findByRole("heading", { name: "Archipelago Loop" });
    expect(screen.queryByRole("link", { name: /Upstream repository/ })).not.toBeInTheDocument();
    expect(screen.getByText("Integration is blocked. See the reasons below.")).toBeInTheDocument();
  });
});
