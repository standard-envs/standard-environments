import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DatasetRequestError } from "@/data/dataset-client";

vi.mock("@/data/eval-planner-client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/eval-planner-client")>();
  return {
    ...actual,
    fetchEvalPlannerCatalog: vi.fn(),
    previewEvalPlanBrief: vi.fn(),
    previewEvalPlanScaffold: vi.fn(),
    previewEvalPlanGym: vi.fn(),
  };
});

import * as client from "@/data/eval-planner-client";

const catalog = vi.mocked(client.fetchEvalPlannerCatalog);
const brief = vi.mocked(client.previewEvalPlanBrief);
const scaffold = vi.mocked(client.previewEvalPlanScaffold);
const gym = vi.mocked(client.previewEvalPlanGym);

import { EvalPlannerPreviews } from "./eval-planner-previews";

/** One query client per render, so a test never reads another's cache. */
function frame(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

/** A provider that stays put across rerenders, so the cache survives a prop change. */
function StableFrame({ children }: { children: ReactNode }) {
  const [client] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const CATALOG = { format: 1 as const, catalog: { gyms: [{ id: "saas-ops" }, { id: "rex-agent-teams" }] } };
const BRIEF = { format: 1 as const, brief: { plan_id: "plan-1", stage: "scaffold_gaps", skill: "skills/x/SKILL.md", markdown: "# Gaps\n\nbody" } };
const FILES = { format: 1 as const, files: { "b.txt": "bee", "a.txt": "ay" }, contract: { gym_id: "g1" } };

const originalCreateObjectURL = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
const originalRevokeObjectURL = Object.getOwnPropertyDescriptor(URL, "revokeObjectURL");

/** Restore an own property on URL to its pre-test descriptor. */
function restoreUrlProperty(key: "createObjectURL" | "revokeObjectURL", descriptor?: PropertyDescriptor) {
  if (descriptor) {
    Object.defineProperty(URL, key, descriptor);
  } else {
    Reflect.deleteProperty(URL, key);
  }
}

beforeEach(() => {
  catalog.mockReset().mockResolvedValue(CATALOG);
  brief.mockReset().mockResolvedValue(BRIEF);
  scaffold.mockReset().mockResolvedValue(FILES);
  gym.mockReset().mockResolvedValue(FILES);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  });
});

afterEach(() => {
  restoreUrlProperty("createObjectURL", originalCreateObjectURL);
  restoreUrlProperty("revokeObjectURL", originalRevokeObjectURL);
  vi.restoreAllMocks();
});

describe("EvalPlannerPreviews", () => {
  it("switches the brief stage and forwards the abort signal", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    expect(screen.getByText("Loading preview.")).toBeInTheDocument();
    expect(await screen.findByText("body")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "seed capture" }));
    expect(brief).toHaveBeenLastCalledWith("plan-1", { stage: "seed_capture" }, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    const passed = brief.mock.calls[0]?.[2];
    expect(passed?.signal).toBeInstanceOf(AbortSignal);
  });

  it("lists scaffold files by name with byte counts and shows the chosen file", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    const names = await screen.findAllByRole("button", { name: /txt/ });
    expect(names.map((node) => node.textContent)).toEqual(["a.txt 2 B", "b.txt 3 B"]);
    await userEvent.click(names[1]);
    expect(screen.getByText("bee").tagName).toBe("PRE");
    expect(screen.getByText("gym_id")).toBeInTheDocument();
  });

  it("falls back to a file that still exists after a refresh drops the chosen one", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    await userEvent.click(await screen.findByRole("button", { name: "b.txt 3 B" }));
    expect(screen.getByText("bee").tagName).toBe("PRE");
    scaffold.mockResolvedValueOnce({ format: 1 as const, files: { "c.txt": "cee" }, contract: {} });
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("cee")).toBeInTheDocument();
    expect(screen.queryByText("bee")).not.toBeInTheDocument();
    scaffold.mockResolvedValueOnce({ format: 1 as const, files: { ...FILES.files, "c.txt": "cee" }, contract: {} });
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("button", { name: "b.txt 3 B" })).toHaveAttribute("aria-pressed", "false");
  });

  it.each([
    ["plan", { planId: "plan-2" }],
    ["plan version", { planVersion: 4 }],
    ["viewer", { userId: "u2" }],
  ])("does not carry a chosen file back to a cached preview of another %s", async (_scope, change) => {
    const first = { userId: "u1", planId: "plan-1", planVersion: 3 };
    const { rerender } = render(<EvalPlannerPreviews {...first} />, { wrapper: StableFrame });
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    expect(await screen.findByText("ay")).toBeInTheDocument();
    rerender(<EvalPlannerPreviews {...first} {...change} />);
    await userEvent.click(await screen.findByRole("button", { name: "b.txt 3 B" }));
    expect(screen.getByText("bee")).toBeInTheDocument();
    rerender(<EvalPlannerPreviews {...first} />);
    expect(screen.getByText("ay")).toBeInTheDocument();
    expect(scaffold).toHaveBeenCalledTimes(2);
  });

  it("keeps a file chosen in the scaffold out of the cached gym preview", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    await userEvent.click(screen.getByRole("button", { name: "Gym preview" }));
    expect(await screen.findByText("ay")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    await userEvent.click(await screen.findByRole("button", { name: "b.txt 3 B" }));
    await userEvent.click(screen.getByRole("button", { name: "Gym preview" }));
    expect(screen.getByText("ay")).toBeInTheDocument();
  });

  it("reads the gym preview through its own query", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    await userEvent.click(screen.getByRole("button", { name: "Gym preview" }));
    expect(await screen.findByRole("button", { name: "a.txt 2 B" })).toBeInTheDocument();
    expect(gym).toHaveBeenCalledWith("plan-1", undefined, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(scaffold).not.toHaveBeenCalled();
  });

  it("keeps loaded content when a refresh fails and retries", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    expect(await screen.findByText("body")).toBeInTheDocument();
    brief.mockRejectedValueOnce(new DatasetRequestError("down", 503));
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
    expect(screen.getByText("body")).toBeInTheDocument();
    const retry = Promise.withResolvers<typeof BRIEF>();
    brief.mockReturnValueOnce(retry.promise);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.queryByText("Refinement is unavailable. Try again later.")).not.toBeInTheDocument();
    expect(screen.getByText("body")).toBeInTheDocument();
    retry.resolve({ ...BRIEF, brief: { ...BRIEF.brief, markdown: "# Next" } });
    expect(await screen.findByRole("heading", { name: "Next" })).toBeInTheDocument();
  });

  it("shows the loading notice in place of the error while a failed first load is retried", async () => {
    brief.mockRejectedValueOnce(new DatasetRequestError("down", 503));
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
    const retry = Promise.withResolvers<typeof BRIEF>();
    brief.mockReturnValueOnce(retry.promise);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByText("Loading preview.")).toBeInTheDocument();
    expect(screen.queryByText("Refinement is unavailable. Try again later.")).not.toBeInTheDocument();
    retry.resolve(BRIEF);
    expect(await screen.findByText("body")).toBeInTheDocument();
  });

  it("names the previews and brief stages in bold, and leaves the world choice as it was", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    for (const group of ["Preview", "Brief stage"]) {
      for (const choice of within(screen.getByRole("group", { name: group })).getAllByRole("button")) {
        expect(choice).toHaveClass("font-bold");
      }
    }
    await userEvent.click(screen.getByRole("button", { name: "Gym preview" }));
    const worlds = within(screen.getByRole("group", { name: "World mode" })).getAllByRole("button");
    for (const world of worlds) expect(world).not.toHaveClass("font-bold");
  });

  it("rereads the preview when the plan version changes and keeps it across a mode switch", async () => {
    const { rerender } = render(<EvalPlannerPreviews userId="u1" planId="plan-1" planVersion={3} />, { wrapper: StableFrame });
    expect(await screen.findByText("body")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    expect(await screen.findByRole("button", { name: "a.txt 2 B" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Brief" }));
    expect(screen.getByText("body")).toBeInTheDocument();
    expect(brief).toHaveBeenCalledTimes(1);
    brief.mockResolvedValueOnce({ ...BRIEF, brief: { ...BRIEF.brief, markdown: "# Version 4" } });
    rerender(<EvalPlannerPreviews userId="u1" planId="plan-1" planVersion={4} />);
    expect(await screen.findByRole("heading", { name: "Version 4" })).toBeInTheDocument();
    expect(brief).toHaveBeenCalledTimes(2);
  });

  it("refuses an invalid plan id before any request", () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="Bad Id" />));
    expect(screen.getByText(/invalid plan id/)).toBeInTheDocument();
    expect(screen.queryByText("Loading preview.")).not.toBeInTheDocument();
    expect(catalog).not.toHaveBeenCalled();
    expect(brief).not.toHaveBeenCalled();
    expect(scaffold).not.toHaveBeenCalled();
    expect(gym).not.toHaveBeenCalled();
  });

  it("copies and downloads the displayed brief and resets copied state on stage change", async () => {
    const createObjectURL = vi.fn(() => "blob:brief");
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    expect(await screen.findByText("body")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Copy brief" }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("# Gaps\n\nbody");
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Download brief" }));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);

    brief.mockResolvedValueOnce({ ...BRIEF, brief: { ...BRIEF.brief, stage: "seed_capture", markdown: "# Seed" } });
    await userEvent.click(screen.getByRole("button", { name: "seed capture" }));
    expect(await screen.findByRole("heading", { name: "Seed" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeInTheDocument();
  });

  it("passes selected gym_id and world to scaffold and gym previews and copies or downloads files", async () => {
    const createObjectURL = vi.fn(() => "blob:file");
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    expect(await screen.findByRole("button", { name: "a.txt 2 B" })).toBeInTheDocument();
    expect(scaffold).toHaveBeenLastCalledWith("plan-1", undefined, expect.objectContaining({ signal: expect.any(AbortSignal) }));

    const gymSelect = screen.getByLabelText("Gym template");
    expect(await screen.findByRole("option", { name: "rex-agent-teams" })).toBeInTheDocument();
    await userEvent.selectOptions(gymSelect, "rex-agent-teams");
    expect(scaffold).toHaveBeenLastCalledWith("plan-1", { gym_id: "rex-agent-teams" }, expect.objectContaining({ signal: expect.any(AbortSignal) }));

    await userEvent.click(screen.getByRole("button", { name: "Captured" }));
    expect(scaffold).toHaveBeenLastCalledWith(
      "plan-1",
      { gym_id: "rex-agent-teams", world: "captured" },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    await userEvent.click(screen.getByRole("button", { name: "Gym preview" }));
    expect(gym).toHaveBeenLastCalledWith(
      "plan-1",
      { gym_id: "rex-agent-teams", world: "captured" },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    await userEvent.click(await screen.findByRole("button", { name: "b.txt 3 B" }));
    await userEvent.click(screen.getByRole("button", { name: "Copy file" }));
    expect(navigator.clipboard.writeText).toHaveBeenLastCalledWith("bee");
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Download file" }));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
  });

  it("refreshes catalog gyms on Refresh and keeps a selected gym visible if omitted", async () => {
    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    const gymSelect = screen.getByLabelText("Gym template") as HTMLSelectElement;
    expect(await screen.findByRole("option", { name: "rex-agent-teams" })).toBeInTheDocument();
    await userEvent.selectOptions(gymSelect, "rex-agent-teams");

    catalog.mockResolvedValueOnce({ format: 1 as const, catalog: { gyms: [{ id: "saas-ops" }, { id: "new-gym" }] } });
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("option", { name: "new-gym" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "rex-agent-teams" })).toBeInTheDocument();
    expect(gymSelect.value).toBe("rex-agent-teams");
  });

  it("retries catalog gym loading without blocking scaffold preview and reports clipboard failures", async () => {
    catalog.mockRejectedValueOnce(new DatasetRequestError("down", 503));
    vi.mocked(navigator.clipboard.writeText).mockRejectedValueOnce(new Error("denied"));

    render(frame(<EvalPlannerPreviews userId="u1" planId="plan-1" />));
    await userEvent.click(screen.getByRole("button", { name: "Scaffold preview" }));
    expect(await screen.findByText("ay")).toBeInTheDocument();
    expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Retry gyms" }));
    expect(await screen.findByRole("option", { name: "saas-ops" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Copy file" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not copy to clipboard.");
  });
});
