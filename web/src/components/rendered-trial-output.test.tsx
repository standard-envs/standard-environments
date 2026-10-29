import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { HtmlOutput, RenderedTrialReview, reviewBundle } from "./rendered-trial-output";

const digest = "a".repeat(64);
const changes = { changes: [{ id: "lead", original_anchor: "lead", revised_anchor: "lead", original_quote: "Old", revised_quote: "Clear", reason: "Lead with the reader's need.", source_references: ["style.md#clarity"] }] };
const items = ["original.html", "revised.html", "changes.json", "provenance.json", "workflow.json"].map((name) => ({ archive: null, member: { name: `artifacts/${name}`, mediaType: name.endsWith("html") ? "text/html" : "application/json", sizeBytes: 100 } }));

afterEach(() => vi.unstubAllGlobals());

it("refuses to render truncated HTML as a complete document", () => {
  render(<HtmlOutput content={{ name: "x.html", mediaType: "text/html", sizeBytes: 5000000, truncated: true, text: "<h1>incomplete</h1>" }} />);
  expect(screen.queryByTitle("Rendered output")).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("complete preview limit");
});

it("renders sandboxed retained revisions and saves general and per-change comments", async () => {
  const saved: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
    if (input.includes("output-comments")) {
      if (init?.method === "POST") {
        const request = JSON.parse(String(init.body));
        const comment = { ...request, archive_name: null, id: String(saved.length), trial_id: "trial", user_id: "user", author: "Reviewer", created_at: "2026-10-28T12:00:00Z" };
        saved.push(comment); return Response.json(comment, { status: 201 });
      }
      return Response.json(saved);
    }
    const name = items.find((item) => input.includes(item.member.name.split("/").at(-1)!))!.member.name.split("/").at(-1)!;
    const content = name === "changes.json" ? JSON.stringify(changes)
      : name === "workflow.json" ? JSON.stringify({ completion_reason: "round_cap", round: 3, round_cap: 3, source_reason: "Source count questions remain unresolved; the supplied evidence cannot settle them." })
      : name === "provenance.json" ? JSON.stringify({ baseline_sha256: digest, output_sha256: { "original.html": digest, "revised.html": digest, "changes.json": digest, "workflow.json": digest } })
      : '<h1 id="lead">Clear</h1><script>alert(1)</script>';
    return Response.json({ name: `artifacts/${name}`, kind: "output-file", media_type: name.endsWith("html") ? "text/html" : "application/json", size_bytes: 100, truncated: false, text: content, artifact_sha256: digest });
  }));
  const user = userEvent.setup();
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><RenderedTrialReview trialId="trial" devUserId="user" items={items} /></QueryClientProvider>);
  const frame = await screen.findByTitle("Rendered output");
  expect(screen.getByText(/Source count questions remain unresolved/)).toBeInTheDocument();
  expect(frame).toHaveAttribute("sandbox", "");
  expect(frame.getAttribute("srcdoc")).not.toContain("<script");
  await user.click(screen.getByRole("tab", { name: "Comments" }));
  await user.type(screen.getByLabelText("Add comment"), "Overall feedback");
  await user.click(screen.getByRole("button", { name: "Save comment" }));
  expect(await screen.findByText("Overall feedback")).toBeInTheDocument();
  await user.click(screen.getByRole("tab", { name: "Changes" }));
  await user.click(screen.getByRole("button", { name: "lead" }));
  expect(screen.getByText("Lead with the reader's need.")).toBeInTheDocument();
  await user.type(screen.getByLabelText("Add comment"), "Change feedback");
  await user.click(screen.getByRole("button", { name: "Save comment" }));
  expect(await screen.findByText("Change feedback")).toBeInTheDocument();
  expect(saved).toEqual([expect.objectContaining({ artifact_sha256: digest, change_id: null }), expect.objectContaining({ artifact_sha256: digest, change_id: "lead" })]);
});


it("prefers the complete final output bundle over retained round drafts", () => {
  const round = items.map((item) => ({ ...item, member: { ...item.member, name: item.member.name.replace("artifacts/", "artifacts/writing/rounds/1/") } }));
  const final = items.map((item) => ({ ...item, member: { ...item.member, name: item.member.name.replace("artifacts/", "artifacts/writing/output/") } }));
  expect(reviewBundle([...round, ...final])?.revised.member.name).toBe("artifacts/writing/output/revised.html");
});


it("selects the final recorded step despite repeated cumulative rounds and lexical order", () => {
  const stage = (step: string, prefix: string) => items.map((item) => ({
    ...item, finalStepName: "a-second-validate",
    member: { ...item.member, name: `steps/${step}/artifacts/writing/${prefix}/${item.member.name.split("/").at(-1)}` },
  }));
  const retained = [
    ...stage("z-first-validate", "output"),
    ...stage("a-second-validate", "rounds/1"),
    ...stage("a-second-validate", "rounds/2"),
    ...stage("a-second-validate", "output"),
    ...stage("unexecuted-third-validate", "output"),
  ];
  expect(reviewBundle(retained)?.revised.member.name).toBe("steps/a-second-validate/artifacts/writing/output/revised.html");
  expect(reviewBundle(retained.map((item) => ({ ...item, finalStepName: "z-first-validate" })))?.revised.member.name)
    .toBe("steps/z-first-validate/artifacts/writing/output/revised.html");
  expect(reviewBundle(retained.map((item) => ({ ...item, finalStepName: "failed-final-validate" })))).toBeNull();
  expect(reviewBundle(retained.map((item) => ({ ...item, finalStepName: null })))).toBeNull();
});

it("uses the final outer archive scope and requires complete sibling provenance/workflow", () => {
  const archived = (step: string) => items.map((item) => ({
    ...item, archive: `steps/${step}/artifacts/writing.tar.gz`, finalStepName: "stopped-after-round-1",
    member: { ...item.member, name: item.member.name.replace("artifacts/", "writing/output/") },
  }));
  const earlier = archived("author");
  const final = archived("stopped-after-round-1");
  expect(reviewBundle([...earlier, ...final])?.revised.archive).toBe("steps/stopped-after-round-1/artifacts/writing.tar.gz");
  expect(reviewBundle(final.filter((item) => !item.member.name.endsWith("provenance.json")))).toBeNull();
  expect(reviewBundle(final.filter((item) => !item.member.name.endsWith("workflow.json")))).toBeNull();
  expect(reviewBundle([...earlier, ...final.filter((item) => !item.member.name.endsWith("provenance.json"))])).toBeNull();
});
