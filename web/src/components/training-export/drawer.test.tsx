import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { TrainingExport } from "./drawer";
import { installTestDialog } from "./test-dialog";
import { loadExport } from "./source";
import { conversation } from "./records";

vi.mock("./source", () => ({ loadExport: vi.fn(), verifyExport: vi.fn() }));
afterEach(cleanup);

it("shows tool arguments and results on both sides and resets approval on removal", async (context) => {
  const showModal = HTMLDialogElement.prototype.showModal;
  context.onTestFinished(installTestDialog());
  const attempts = ["mugs", "cups"].map((item, index) => ({
    job: "job", task: "task", name: "inventory", family: "stock", trial: item,
    digest: "version", judge: "judge", reward: 1 - index, solved: !index, model: "model", harness: "agent",
    messages: conversation({ schema_version: "ATIF-v1.7", steps: [
      { step_id: 1, source: "user", message: "Count the mugs" },
      { step_id: 2, source: "agent", tool_calls: [{ tool_call_id: "id", function_name: "lookup", arguments: { item } }],
        observation: { results: [{ source_call_id: "id", content: "Found " + item }] } },
      { step_id: 3, source: "agent", message: "Counted " + item },
    ] }, ["lookup"]),
  }));
  vi.mocked(loadExport).mockResolvedValue({ attempts, issues: [], tasks: 1, trials: 2 });
  render(<TrainingExport scope={{ name: "Stock", id: "list", custom: true, viewer: "me", total: 1 }} close={vi.fn()} />);
  expect(HTMLDialogElement.prototype.showModal).toBe(showModal);
  fireEvent.click(screen.getByText("DPO"));
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByText("Preview dataset"));
  const panels = await screen.findAllByText("Inspect conversation");
  expect(panels).toHaveLength(2);
  for (const panel of panels) fireEvent.click(panel);
  expect(screen.getByText("Found mugs")).toBeVisible();
  expect(screen.getByText("Found cups")).toBeVisible();
  for (const label of screen.getAllByText("lookup")) fireEvent.click(label);
  expect(screen.getByText(/"item": "cups"/, { selector: "details details pre" })).toBeVisible();
  fireEvent.click(screen.getByLabelText(/I reviewed/));
  expect(screen.getByText("Download JSONL")).toBeEnabled();
  fireEvent.click(screen.getByText("Remove"));
  expect(screen.queryByText("Download JSONL")).toBeNull();
  fireEvent.click(screen.getByText(/Restore removed/));
  expect(screen.getByText("Download JSONL")).toBeDisabled();
});
