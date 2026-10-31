import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { QaBenchmarkList } from "@/data/task-qa-client";
import { BenchmarkPicksCard } from "./benchmark-picks-card";

vi.mock("@/components/custom-benchmark-cards", () => ({
  useTaxonomyLabels: () => (key: string) => (key === "finance_accounting" ? "Finance" : key),
}));

/** A shown two-pick list, as the session read returns it. */
function list(overrides: Partial<QaBenchmarkList> = {}): QaBenchmarkList {
  return {
    kind: "benchmark_picks",
    proposal_id: "list",
    turn_id: "turn",
    status: "proposed",
    picks: [
      { task_id: "one", name: "acme/ledger", title: "Ledger", benchmark: "finance-work", reason: "Short and keyless", required_keys: [] },
      { task_id: "two", name: "acme/audit", title: "Audit", benchmark: "office-work", reason: "Covers review", required_keys: ["HF_TOKEN"] },
    ],
    keep: [],
    benchmark: {
      name: "Ledger work",
      description: "Quickest model on ledger tasks.",
      domain_keys: ["finance_accounting"],
      capability_keys: ["data_analysis"],
      environment_keys: [],
      tags: ["quarterly"],
    },
    build: {},
    ...overrides,
  };
}

/** The list item for one pick. */
function pick(name: string) {
  return within(screen.getByText(name).closest("li")!);
}

describe("BenchmarkPicksCard", () => {
  it("shows each pick's name, source benchmark and reason", () => {
    render(<BenchmarkPicksCard list={list()} />);

    expect(screen.getByRole("heading", { name: /Ledger work · Waiting for your go/ })).toBeInTheDocument();
    expect(pick("acme/ledger").getByText(/finance-work/)).toBeInTheDocument();
    expect(pick("acme/ledger").getByText("Short and keyless")).toBeInTheDocument();
    expect(pick("acme/audit").getByText(/office-work/)).toBeInTheDocument();
  });

  it("shows every field a build would write, leaving out empty ones", () => {
    render(<BenchmarkPicksCard list={list()} />);

    expect(screen.getByText("Domains: Finance")).toBeInTheDocument();
    expect(screen.getByText("Capabilities: data_analysis")).toBeInTheDocument();
    expect(screen.getByText("Tags: quarterly")).toBeInTheDocument();
    expect(screen.queryByText(/^Environments:/)).not.toBeInTheDocument();
  });

  it("shows a tag as stored, even one that matches a taxonomy key", () => {
    const fields = { ...list().benchmark, tags: ["finance_accounting"] };
    render(<BenchmarkPicksCard list={list({ benchmark: fields })} />);

    expect(screen.getByText("Tags: finance_accounting")).toBeInTheDocument();
  });

  it("names the keys a pick needs, from the task and not the agent's reason", () => {
    render(<BenchmarkPicksCard list={list()} />);

    expect(pick("acme/audit").getByText("Needs HF_TOKEN")).toBeInTheDocument();
    expect(pick("acme/ledger").queryByText(/^Needs/)).not.toBeInTheDocument();
  });

  it("shows the members a settled list keeps", () => {
    render(<BenchmarkPicksCard list={list({ keep: [{ task_id: "own", name: "me/own-task" }] })} />);

    expect(screen.getByText("Stays in the benchmark")).toBeInTheDocument();
    expect(screen.getByText("me/own-task")).toBeInTheDocument();
  });

  it("queues nothing on a list replaced before its build", () => {
    render(<BenchmarkPicksCard list={list({ status: "replaced" })} />);

    expect(screen.getByRole("heading", { name: /Replaced by a later list/ })).toBeInTheDocument();
    expect(screen.queryByText(/· queued/)).not.toBeInTheDocument();
  });

  it("keeps what a replaced build did and queues nothing more", () => {
    const replaced = list({
      status: "replaced",
      build: { benchmark_id: "benchmark", picks: { one: { status: "added", fork_id: "fork" } } },
    });
    render(<BenchmarkPicksCard list={replaced} builtBenchmarkId="benchmark" />);

    expect(pick("acme/ledger").getByText(/· added/)).toBeInTheDocument();
    expect(pick("acme/audit").queryByText(/· queued/)).not.toBeInTheDocument();
  });

  it("moves a pick from queued to added as the build proceeds", () => {
    const building = list({
      status: "building",
      build: { benchmark_id: "benchmark", picks: { one: { status: "added", fork_id: "fork" } } },
    });
    render(<BenchmarkPicksCard list={building} builtBenchmarkId="benchmark" />);

    expect(pick("acme/ledger").getByText(/· added/)).toBeInTheDocument();
    expect(pick("acme/audit").getByText(/· queued/)).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("names why a pick was left out", () => {
    const built = list({
      status: "built",
      build: {
        benchmark_id: "benchmark",
        picks: {
          one: { status: "refused", detail: "cannot fork this one" },
          two: { status: "stale", successor: "acme/audit-2" },
        },
      },
    });
    render(<BenchmarkPicksCard list={built} builtBenchmarkId="benchmark" />);

    expect(pick("acme/ledger").getByText("cannot fork this one")).toBeInTheDocument();
    expect(pick("acme/audit").getByText("Replaced by acme/audit-2")).toBeInTheDocument();
  });

  it("links a built benchmark", () => {
    const built = list({ status: "built", build: { benchmark_id: "benchmark", picks: {} } });
    render(<BenchmarkPicksCard list={built} builtBenchmarkId="benchmark" />);

    expect(screen.getByRole("link", { name: "Open benchmark" })).toHaveAttribute("href", "/benchmarks/custom/benchmark");
  });

  it("says an older list's benchmark is deleted once the chat has built another", () => {
    render(<BenchmarkPicksCard list={list({ status: "built", build: { benchmark_id: "gone" } })} builtBenchmarkId="rebuilt" />);

    expect(screen.getByRole("heading", { name: /Benchmark deleted/ })).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("says a deleted benchmark is deleted and links nothing", () => {
    const built = list({ status: "built", build: { benchmark_id: "benchmark", picks: {} } });
    render(<BenchmarkPicksCard list={built} builtBenchmarkId={null} />);

    expect(screen.getByRole("heading", { name: /Benchmark deleted/ })).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("marks a list a later one replaced", () => {
    render(<BenchmarkPicksCard list={list({ status: "replaced" })} />);

    expect(screen.getByRole("heading", { name: /Replaced by a later list/ })).toBeInTheDocument();
  });
});
