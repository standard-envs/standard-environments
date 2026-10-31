import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import { findingCounts, GEAnalysisResults } from "./ge-analysis-results";

vi.mock("@/data/analyses-client", () => ({
  fetchAnalysis: vi.fn(async () => ({ entryFile: "SUMMARY.md", files: [{ path: "SUMMARY.md" }, { path: "results.csv" }], producer: "run-analysis@0.3.0", createdAt: "2026-10-12T12:00:00Z" })),
  fetchAnalysisFile: vi.fn(async (_id, path) => ({ path, content: path === "SUMMARY.md" ? "# Existing master summary\nPreserve the analyst narrative." : "task_name,passed,error_type,weaknesses,improvement\ntask-a,True,,,Keep evidence checks\ntask-b,False,infra_error,Timeout; Timeout,Fix grader\ntask-c,,,," })),
}));
afterEach(cleanup);

it("reuses existing report findings without counting missing classifications as errors or passes", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  expect(await screen.findByText("1/2")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Existing master summary" })).toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Patterns" })).getByText("infra error")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open complete GE Analyze report" })).toHaveAttribute("href", "/benchmarks/analyses/saved-report");
});

/** The report opens with how many executions passed and the commonest error cause. */
it("leads the report with the pass count and the most common error cause", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  // results.csv writes passed=False for failed and ungraded attempts too, so the count is not "scored".
  const lead = await screen.findByText(/executions passed/);
  expect(lead).toHaveTextContent("1 of 2 executions passed. The most common error cause is infra error, recorded on 1 of 3 executions.");
});

/** Report prose sizing reaches the analyst's Markdown, never the report's own small captions. */
it("sizes only the analyst's Markdown as report prose, not the report's own captions", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  const heading = await screen.findByRole("heading", { name: "Existing master summary" });
  expect(heading.closest(".report-prose")).not.toBeNull();
  expect(screen.getByText(/Categories are the analyst/).closest(".report-prose")).toBeNull();
});

/** Several reports on one page keep unique ids, so each section is named by its own heading. */
it("keeps each report's section labels pointing at its own headings when several reports render", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /><GEAnalysisResults analysisId="other-report" /></QueryClientProvider>);
  await waitFor(() => expect(screen.getAllByRole("region", { name: "Patterns" })).toHaveLength(2));
  const ids = [...document.querySelectorAll("[id]")].map((el) => el.id);
  expect(new Set(ids).size).toBe(ids.length);
  for (const region of document.querySelectorAll("section[aria-labelledby]")) {
    const label = document.getElementById(region.getAttribute("aria-labelledby")!);
    expect(region.contains(label)).toBe(true);
  }
});

it("counts each exact weakness at most once per execution", () => {
  expect(findingCounts([{ weaknesses: "Timeout; Timeout; Poor search" }, { weaknesses: "Timeout" }, {}], "weaknesses")).toEqual([["Timeout", 2], ["Poor search", 1]]);
});

it("opens a task's own report from its analysis_path row", async () => {
  const { fetchAnalysisFile } = await import("@/data/analyses-client");
  vi.mocked(fetchAnalysisFile).mockImplementation(async (_id, path) => ({ path, content: path === "SUMMARY.md" ? "# Master" : path === "sections/unclassified/tasks/task-b.md" ? "# Task B report\nThe grader timed out." : "task_name,passed,error_type,analysis_path\ntask-b,False,infra_error,sections/unclassified/tasks/task-b.md" }) as never);
  const user = userEvent.setup();
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  await user.click(await screen.findByRole("button", { name: /task-b/ }));
  expect(await screen.findByRole("heading", { name: "Task B report" })).toBeInTheDocument();
  expect(vi.mocked(fetchAnalysisFile)).toHaveBeenCalledWith("saved-report", "sections/unclassified/tasks/task-b.md", expect.anything());
});

/** A report whose summary and task reports cite its other files, as run-analysis writes them. */
async function citingReport(files: Record<string, string>) {
  const { fetchAnalysis, fetchAnalysisFile } = await import("@/data/analyses-client");
  // jsdom has no scrollIntoView; opening a cited file scrolls the panel into view.
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  onTestFinished(() => void delete (Element.prototype as Partial<Element>).scrollIntoView);
  vi.mocked(fetchAnalysis).mockResolvedValueOnce({ entryFile: "SUMMARY.md", files: Object.keys(files).map((path) => ({ path })), producer: "run-analysis@0.6.0", createdAt: "2026-10-18T12:00:00Z" } as never);
  vi.mocked(fetchAnalysisFile).mockImplementation(async (_id, path) => ({ path, content: files[path] }) as never);
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  return vi.mocked(fetchAnalysisFile);
}

const CITED_CSV = "task_name,capability_label,outcome,passed,reward,error_type,analysis_path\ntask-b,unclassified,scored,False,0,infra_error,sections/unclassified/tasks/task-b.md\n";

/** Bug (principal, 2026-10-18): the summary's results.csv link resolved against the benchmark
 *  page and failed with a UUID error; it now opens the results table in place. */
it("opens the summary's results.csv link in the report files panel instead of leaving the page", async () => {
  const user = userEvent.setup();
  await citingReport({ "SUMMARY.md": "# Master\nLine items are in [results.csv](results.csv).", "results.csv": CITED_CSV });
  await user.click(await screen.findByRole("button", { name: "results.csv" }));
  const panel = screen.getByRole("region", { name: /Report files/ });
  expect(within(panel).getByRole("button", { name: /Report files/ })).toHaveAttribute("aria-expanded", "true");
  expect(await within(panel).findByRole("table", { name: "Analysis results" })).toHaveTextContent("infra_error");
  expect(screen.queryByRole("link", { name: "results.csv" })).toBeNull();
});

/** A task report's relative citation opens the cited section file here, resolved from the task's own path. */
it("opens a task report's citation of its group analysis in the report files panel", async () => {
  const user = userEvent.setup();
  await citingReport({
    "SUMMARY.md": "# Master", "results.csv": CITED_CSV,
    "sections/unclassified/tasks/task-b.md": "# Task B report\nSee [the group analysis](../analysis.md).",
    "sections/unclassified/analysis.md": "# Group analysis\nThe grader timed out on every task.",
  });
  await user.click(await screen.findByRole("button", { name: /task-b/ }));
  await user.click(await screen.findByRole("button", { name: "the group analysis" }));
  const panel = screen.getByRole("region", { name: /Report files/ });
  expect(await within(panel).findByRole("heading", { name: "Group analysis" })).toBeInTheDocument();
});

/** Every selected run mounts a report, so the files panel reads nothing until it is opened. */
it("keeps the report files panel closed and unread until it is expanded", async () => {
  const user = userEvent.setup();
  const read = await citingReport({ "SUMMARY.md": "# Master", "results.csv": CITED_CSV, "sections/unclassified/summary.md": "# Group summary" });
  await screen.findByRole("heading", { name: "Master" });
  expect(screen.queryByRole("navigation", { name: "Analysis files" })).toBeNull();
  const reads = read.mock.calls.length;
  await user.click(screen.getByRole("button", { name: /Report files/ }));
  const files = await screen.findByRole("navigation", { name: "Analysis files" });
  await waitFor(() => expect(read.mock.calls.length).toBeGreaterThan(reads));
  expect(within(files).getByRole("button", { name: "Results table" })).toBeInTheDocument();
});

/** A relative link to a file the report did not keep (a raw trajectory) cannot open
 *  anywhere, so it is text rather than a link that resolves against this page. */
it("shows a task report's link to an unretained file as text, not a broken link", async () => {
  const user = userEvent.setup();
  await citingReport({
    "SUMMARY.md": "# Master", "results.csv": CITED_CSV,
    "sections/unclassified/tasks/task-b.md": "# Task B report\nEvidence: [trajectory](../../../raw/fe60/task-b/agent/trajectory.json).",
  });
  await user.click(await screen.findByRole("button", { name: /task-b/ }));
  expect(await screen.findByText("trajectory")).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "trajectory" })).toBeNull();
  expect(screen.queryByRole("button", { name: "trajectory" })).toBeNull();
});

/** Bug (principal, 2026-10-19): each task showed once per execution and the files panel repeated
 *  the master summary; tasks now show once and the capability group's analysis is in the report. */
it("lists each task once with its executions and shows the capability group analysis beside the summary", async () => {
  const user = userEvent.setup();
  const rows = ["task-b,unclassified,scored,False,0,agent_wrong_output", "task-b,unclassified,scored,True,0.25,", "task-c,unclassified,scored,True,0.7,"];
  const read = await citingReport({
    "SUMMARY.md": "# Master", "results.csv": `task_name,capability_label,outcome,passed,reward,error_type,analysis_path\n${rows.map((row) => `${row},sections/unclassified/tasks/${row.split(",")[0]}.md`).join("\n")}\n`,
    "sections/unclassified/analysis.md": "# Group analysis\nReviews missed the causal mechanism.",
    "sections/unclassified/tasks/task-b.md": "# Task B report",
  });
  const tasks = await screen.findByRole("region", { name: /Task analyses/ });
  expect(within(tasks).getAllByRole("button")).toHaveLength(2);
  expect(within(tasks).getByRole("button", { name: /task-b/ })).toHaveTextContent("1 of 2 passed · 0.00 · 0.25");
  const group = screen.getByRole("region", { name: /Capability group analysis/ });
  expect(await within(group).findByRole("heading", { name: "Group analysis" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: /Report files/ }));
  const panel = screen.getByRole("region", { name: /Report files/ });
  expect(await within(panel).findByRole("table", { name: "Analysis results" })).toBeInTheDocument();
  expect(within(panel).queryByRole("heading", { name: "Master" })).toBeNull();
  expect(read.mock.calls.filter(([, path]) => path === "SUMMARY.md")).toHaveLength(1);
});

/** PR 1102 review: a report's groups and tasks open fresh when another analysis is picked in place. */
it("opens a newly picked report's only group even after the previous report's group was collapsed", async () => {
  const user = userEvent.setup();
  const files = { "SUMMARY.md": "# Master", "results.csv": CITED_CSV, "sections/unclassified/analysis.md": "# Group analysis" };
  const { fetchAnalysis } = await import("@/data/analyses-client");
  vi.mocked(fetchAnalysis).mockResolvedValue({ entryFile: "SUMMARY.md", files: Object.keys(files).map((path) => ({ path })), producer: "run-analysis@0.6.0", createdAt: "2026-10-18T12:00:00Z" } as never);
  onTestFinished(() => void vi.mocked(fetchAnalysis).mockReset());
  await citingReport(files);
  const client = new QueryClient();
  cleanup();
  const { rerender } = render(<QueryClientProvider client={client}><GEAnalysisResults analysisId="second-report" /></QueryClientProvider>);
  await screen.findByRole("button", { name: /Unclassified/ });
  // Picking back an analysis already read renders it at once, with no loading state between.
  rerender(<QueryClientProvider client={client}><GEAnalysisResults analysisId="first-report" /></QueryClientProvider>);
  await screen.findByRole("button", { name: /Unclassified/ });
  await user.click(await screen.findByRole("button", { name: /Unclassified/ }));
  expect(screen.getByRole("button", { name: /Unclassified/ })).toHaveAttribute("aria-expanded", "false");
  rerender(<QueryClientProvider client={client}><GEAnalysisResults analysisId="second-report" /></QueryClientProvider>);
  await waitFor(() => expect(screen.getByRole("button", { name: /Unclassified/ })).toHaveAttribute("aria-expanded", "true"));
});

/** PR 1102 review: two versions of one task keep their own rows and reports. */
it("keeps two task versions with one name as separate rows", async () => {
  const csv = "task_id,task_name,passed,reward,analysis_path\nv1,task-b,True,1,sections/unclassified/tasks/task-b.md\nv2,task-b,False,0,sections/unclassified/tasks/task-b-2.md\n";
  await citingReport({ "SUMMARY.md": "# Master", "results.csv": csv });
  const tasks = await screen.findByRole("region", { name: /Task analyses/ });
  expect(within(tasks).getAllByRole("button", { name: /task-b/ })).toHaveLength(2);
});

/** Review (run-analysis 0.9.0): one task on two configurations has two summaries, so it is two rows. */
it("keeps one task's configurations as separate rows, each opening its own summary", async () => {
  const user = userEvent.setup();
  const base = "sections/unclassified/tasks/task-b";
  const csv = `task_id,task_name,configuration,passed,reward,analysis_path\nt1,task-b,cc · m · low,True,1,${base}/cc-m-low/summary.md\nt1,task-b,cc · m · max,False,0,${base}/cc-m-max/summary.md\n`;
  const fetchFile = await citingReport({ "SUMMARY.md": "# Master", "results.csv": csv, [`${base}/cc-m-low/summary.md`]: "# Low", [`${base}/cc-m-max/summary.md`]: "# Max" });
  const tasks = await screen.findByRole("region", { name: /Task analyses/ });
  expect(within(tasks).getAllByRole("button", { name: /task-b/ })).toHaveLength(2);
  await user.click(within(tasks).getByRole("button", { name: /cc · m · max/ }));
  await waitFor(() => expect(fetchFile).toHaveBeenCalledWith("saved-report", `${base}/cc-m-max/summary.md`, expect.anything()));
});

/** Review (Codex, PR 1139): each configuration's verdict on one earlier suggestion is its own row. */
it("labels recommendations and verdicts with their configuration and keeps one verdict per configuration", async () => {
  /** One configuration's no-change verdict on the same earlier suggestion. */
  const verdict = (configuration: string) => ({ id: "task-b:1", task: "task-b", configuration, verdict: "no_change", evidence: `Seen on ${configuration}` });
  const recommendations = { suggestions: [{ id: "task-b@v1/low:1", task: "task-b", configuration: "cc · m · low", where: "grader", change: "Accept it.", expect: "Passes." }], verdicts: [verdict("cc · m · low"), verdict("cc · m · max")] };
  await citingReport({ "SUMMARY.md": "# Master", "results.csv": "task_id,task_name,passed\nt1,task-b,True\n", "recommendations.json": JSON.stringify(recommendations) });
  const section = await screen.findByRole("region", { name: /Recommendations/ });
  expect(within(section).getByText(/task-b · cc · m · low$/)).toBeTruthy();
  expect(within(section).getByText("Seen on cc · m · low")).toBeTruthy();
  expect(within(section).getByText("Seen on cc · m · max")).toBeTruthy();
  expect(within(section).getByText(/task-b · cc · m · max · no change/)).toBeTruthy();
});

/** PR 1102 review: every execution shows its outcome, and an unrecorded one is not counted as a miss. */
it("labels every execution of a task and leaves unrecorded outcomes out of its pass count", async () => {
  const user = userEvent.setup();
  const csv = "task_id,task_name,passed,reward,weaknesses,analysis_path\nt1,task-b,True,1,,sections/unclassified/tasks/task-b.md\nt1,task-b,,,,sections/unclassified/tasks/task-b.md\nt1,task-b,False,0,Missed the race,sections/unclassified/tasks/task-b.md\n";
  await citingReport({ "SUMMARY.md": "# Master", "results.csv": csv, "sections/unclassified/tasks/task-b.md": "# Task B report" });
  const row = await screen.findByRole("button", { name: /task-b/ });
  expect(row).toHaveTextContent("1 of 2 passed · 1 not recorded");
  await user.click(row);
  for (const label of ["Execution 1 · passed · 1.00", "Execution 2 · not recorded", "Execution 3 · missed · 0.00"]) expect(screen.getByText(label)).toBeInTheDocument();
});

/** Integrity stays distinct from pass, miss, and unrecorded task-score labels. */
it("labels integrity evidence before legacy pass flags and missing task-score verdicts", async () => {
  const user = userEvent.setup();
  const path = "sections/unclassified/tasks/task-b.md";
  const csv = `task_id,task_name,passed,reward,machine_result_role,analysis_path
t1,task-b,True,1,execution_integrity,${path}
t1,task-b,,1,execution_integrity,${path}
t1,task-b,True,1,task_score,${path}
t1,task-b,False,0,task_score,${path}
t1,task-b,,,task_score,${path}
`;
  await citingReport({ "SUMMARY.md": "# Master", "results.csv": csv, [path]: "# Task B report" });
  await user.click(await screen.findByRole("button", { name: /task-b/ }));

  for (const label of [
    "Execution 1 · Execution integrity · 1.00",
    "Execution 2 · Execution integrity · 1.00",
    "Execution 3 · passed · 1.00",
    "Execution 4 · missed · 0.00",
    "Execution 5 · not recorded",
  ]) {
    expect(screen.getByText(label)).toBeInTheDocument();
  }
});

/** Analysis 599006a8 (2026-10-27) read "47 of 50 executions passed" without saying it counted any
 *  reward above 0, while the leaderboards counted 3 at full marks; a 0.10.0 report names its rule. */
it("states the pass rule beside the pass count", async () => {
  const { fetchAnalysisFile } = await import("@/data/analyses-client");
  vi.mocked(fetchAnalysisFile).mockImplementation(async (_id, path) => ({ path, content: path === "SUMMARY.md" ? "# Master" : "task_name,passed,pass_rule,error_type\ntask-a,True,reward above 0; no pass bar was set,\ntask-b,False,reward above 0; no pass bar was set,agent_wrong_output" }) as never);
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  expect(await screen.findByText(/executions passed/)).toHaveTextContent("1 of 2 executions passed (reward above 0; no pass bar was set).");
  expect(screen.getByText("Passed (reward above 0; no pass bar was set)")).toBeInTheDocument();
});

/** Analysis 599006a8 (2026-10-27): ge-d07 and ge-d07-llm-judge give the agent the same files and were
 *  read as two tasks. Since run-analysis 0.10.0 they share one page, so the report shows one row. */
it("shows a problem's tasks that share a page as one row naming each task", async () => {
  const user = userEvent.setup();
  const page = "sections/unclassified/tasks/ge-d07/codex-gpt-6-luna-max-d325115a/summary.md";
  const row = (id: string, name: string, reward: string) => `${id},code-review-team/${name},codex · gpt-6-luna · max,True,${reward},${page}`;
  const csv = `task_id,task_name,configuration,passed,reward,analysis_path\n${row("d9f5dd71", "ge-d07", "0.25")}\n${row("e1cdbde7", "ge-d07-llm-judge", "0.5")}\n`;
  const fetchFile = await citingReport({ "SUMMARY.md": "# Master", "results.csv": csv, [page]: "# ge-d07 page" });
  const tasks = await screen.findByRole("region", { name: /Task analyses/ });
  const [only] = within(tasks).getAllByRole("button", { name: /ge-d07/ });
  expect(within(tasks).getAllByRole("button", { name: /ge-d07/ })).toHaveLength(1);
  expect(only).toHaveTextContent("code-review-team/ge-d07, code-review-team/ge-d07-llm-judge");
  await user.click(only);
  expect(screen.getByText("Execution 2 · code-review-team/ge-d07-llm-judge · passed · 0.50")).toBeInTheDocument();
  await waitFor(() => expect(fetchFile).toHaveBeenCalledWith("saved-report", page, expect.anything()));
});
