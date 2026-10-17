import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { JsonValue, VerifierModes } from "@/contracts";
import { DraftHasChangesError } from "@/data/authoring-client";
import schemaWire from "@/data/__fixtures__/authoring-task-schema.json";
import codeReviewTask from "@/data/__fixtures__/code-review-team-task-toml.json";

import type { AuthoringTaskSchema } from "@/data/authoring-client";

import { ConfigSection, setOperation, stageOperation } from "./harbor-config-fields";
import { TaskTomlPanel } from "./task-toml-panel";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const config = codeReviewTask.config as Record<string, JsonValue>;
const verifierModes = codeReviewTask.verifier_modes as VerifierModes;
// ge-d07-llm-judge: seven reviewer steps with no [steps.verifier], then the validator.
const SECURITY = 0;
const VALIDATOR = 7;

/** A fresh query client per test, so schema reads never leak between tests. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

/** Serves the recorded task schema and fails any other request. */
function stubSchema() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith("/authoring/task-schema")) {
      return new Response(JSON.stringify(schemaWire), { status: 200 });
    }
    return new Response("unexpected", { status: 500 });
  }));
}

/** The read row holding one field's Edit button. */
function row(path: string) {
  return screen.getByRole("button", { name: `Edit ${path}` }).parentElement as HTMLElement;
}

afterEach(() => vi.unstubAllGlobals());

describe("setOperation", () => {
  it("nests a value under the deepest table that exists", () => {
    expect(setOperation(config, ["steps", SECURITY, "verifier", "environment_mode"], "shared")).toEqual({
      op: "set",
      path: ["steps", SECURITY, "verifier"],
      value: { environment_mode: "shared" },
    });
  });

  it("sets the field itself when its table exists", () => {
    expect(setOperation(config, ["steps", VALIDATOR, "verifier", "environment_mode"], "shared")).toEqual({
      op: "set",
      path: ["steps", VALIDATOR, "verifier", "environment_mode"],
      value: "shared",
    });
  });
});

describe("stageOperation", () => {
  const verifier = ["steps", SECURITY, "verifier"];

  it("folds a field edit into a staged set of its table, so no two paths overlap", () => {
    const staged = stageOperation([], { op: "set", path: verifier, value: { environment_mode: "separate" } });
    expect(stageOperation(staged, { op: "set", path: [...verifier, "timeout_sec"], value: 300 })).toEqual([
      { op: "set", path: verifier, value: { environment_mode: "separate", timeout_sec: 300 } },
    ]);
    expect(stageOperation(staged, { op: "remove", path: [...verifier, "environment_mode"] })).toEqual([
      { op: "set", path: verifier, value: {} },
    ]);
  });

  it("replaces the same path and drops edits beneath a table that is set whole", () => {
    const staged = [
      { op: "set" as const, path: [...verifier, "timeout_sec"], value: 300 },
      { op: "set" as const, path: ["verifier", "environment_mode"], value: "shared" },
    ];
    expect(stageOperation(staged, { op: "set", path: verifier, value: { environment_mode: "shared" } })).toEqual([
      { op: "set", path: ["verifier", "environment_mode"], value: "shared" },
      { op: "set", path: verifier, value: { environment_mode: "shared" } },
    ]);
  });
});

describe("TaskTomlPanel", () => {
  it("shows the task's and each step's verifier mode", async () => {
    stubSchema();
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={vi.fn()} />,
      { wrapper: wrapper() },
    );

    const panel = await screen.findByRole("region", { name: "task.toml" });
    expect(await within(panel).findByText(/Harbor \S+ · schema/)).toBeInTheDocument();
    expect(row("verifier.environment_mode")).toHaveTextContent("shared");
    expect(row(`steps.${VALIDATOR}.verifier.environment_mode`)).toHaveTextContent("separate");
    expect(row(`steps.${SECURITY}.verifier.environment_mode`)).toHaveTextContent("unset");
    // A null schema default names no default rather than printing one.
    expect(row(`steps.${SECURITY}.verifier.environment_mode`)).not.toHaveTextContent(/default (undefined|null)/);
    expect(row("verifier.timeout_sec")).toHaveTextContent("120");
    // Harbor's resolution, from the read: a step with no mode of its own runs the task's.
    expect(row("verifier.environment_mode")).toHaveTextContent("runs shared");
    expect(row(`steps.${SECURITY}.verifier.environment_mode`)).toHaveTextContent(
      "runs shared · inherited from [verifier]",
    );
    expect(row(`steps.${VALIDATOR}.verifier.environment_mode`)).toHaveTextContent("runs separate");
    expect(row(`steps.${VALIDATOR}.verifier.environment_mode`)).not.toHaveTextContent("inherited");
    expect(screen.getByTestId("task-toml-source")).toHaveTextContent('environment_mode = "separate"');
  });

  it("stages a step's verifier mode and saves it as one compilable operation", async () => {
    stubSchema();
    const user = userEvent.setup();
    const onSave = vi.fn(async () => undefined);
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={onSave} />,
      { wrapper: wrapper() },
    );

    const path = `steps.${SECURITY}.verifier.environment_mode`;
    await user.click(await screen.findByRole("button", { name: `Edit ${path}` }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "separate");

    expect(screen.getByText("1 change staged")).toBeInTheDocument();
    expect(row(path)).toHaveTextContent("separate");
    expect(row(path)).toHaveTextContent("staged");
    // The resolution describes the saved file, so it goes while an edit is staged.
    expect(row(path)).not.toHaveTextContent("runs ");
    await user.click(screen.getByRole("button", { name: "Save as new version" }));

    expect(onSave).toHaveBeenCalledWith(schemaWire.schema_digest, [
      { op: "set", path: ["steps", SECURITY, "verifier"], value: { environment_mode: "separate" } },
    ]);
    expect(await screen.findByText("task.toml")).toBeInTheDocument();
    expect(screen.queryByText("1 change staged")).not.toBeInTheDocument();
  });

  it("shows the raw file when the pinned Harbor no longer parses it", async () => {
    stubSchema();
    render(
      <TaskTomlPanel taskToml={"[task\nname = 1"} config={null} verifierModes={null} devUserId="dev" onSave={vi.fn()} />,
      { wrapper: wrapper() },
    );

    expect(await screen.findByText(/does not parse/)).toBeInTheDocument();
    expect(screen.getByTestId("task-toml-source")).toHaveTextContent("[task");
    expect(screen.queryByRole("button", { name: /^Edit / })).not.toBeInTheDocument();
  });

  it("shows fields without Harbor's resolution when the modes are unknown", async () => {
    stubSchema();
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={null} devUserId="dev" onSave={vi.fn()} />,
      { wrapper: wrapper() },
    );

    await screen.findByRole("button", { name: "Edit verifier.environment_mode" });
    expect(row("verifier.environment_mode")).toHaveTextContent("shared");
    expect(row("verifier.environment_mode")).not.toHaveTextContent("runs ");
  });

  it("drops a staged value that is removed again instead of staging a remove", async () => {
    stubSchema();
    const user = userEvent.setup();
    const onSave = vi.fn(async () => undefined);
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={onSave} />,
      { wrapper: wrapper() },
    );

    const path = `steps.${SECURITY}.verifier.environment_mode`;
    await user.click(await screen.findByRole("button", { name: `Edit ${path}` }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "separate");
    expect(screen.getByText("1 change staged")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: `Edit ${path}` }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "");

    expect(screen.queryByText(/change staged/)).not.toBeInTheDocument();
    expect(row(path)).not.toHaveTextContent("staged");
    expect(onSave).not.toHaveBeenCalled();
  });

  it("builds a second edit under a new table on the first, so both compile", async () => {
    stubSchema();
    const user = userEvent.setup();
    const onSave = vi.fn(async () => undefined);
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={onSave} />,
      { wrapper: wrapper() },
    );

    await user.click(await screen.findByRole("button", { name: `Edit steps.${SECURITY}.verifier.environment_mode` }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "separate");
    await user.click(screen.getByRole("button", { name: `Edit steps.${SECURITY}.verifier.timeout_sec` }));
    const timeout = screen.getByRole("spinbutton", { name: "Timeout Sec" });
    await user.clear(timeout);
    await user.type(timeout, "300");
    await user.tab();
    await user.click(screen.getByRole("button", { name: "Save as new version" }));

    // The compiler refuses overlapping paths, so the second edit joins the new table's set.
    expect(onSave).toHaveBeenCalledWith(schemaWire.schema_digest, [
      { op: "set", path: ["steps", SECURITY, "verifier"], value: { environment_mode: "separate", timeout_sec: 300 } },
    ]);
  });

  it("stages nothing when a field is opened and left unchanged", async () => {
    stubSchema();
    const user = userEvent.setup();
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={vi.fn()} />,
      { wrapper: wrapper() },
    );

    for (const path of ["verifier.timeout_sec", `steps.${SECURITY}.verifier.timeout_sec`]) {
      await user.click(await screen.findByRole("button", { name: `Edit ${path}` }));
      await user.click(screen.getByRole("spinbutton", { name: "Timeout Sec" }));
      await user.tab();
      await user.click(screen.getByRole("button", { name: "Done" }));
    }

    expect(screen.queryByText(/changes? staged/)).not.toBeInTheDocument();
  });

  it("locks editing while a save is in flight, so no later edit is dropped", async () => {
    stubSchema();
    const user = userEvent.setup();
    let finish: () => void = () => undefined;
    const onSave = vi.fn(() => new Promise<void>((resolve) => { finish = resolve; }));
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={onSave} />,
      { wrapper: wrapper() },
    );

    await user.click(await screen.findByRole("button", { name: `Edit steps.${SECURITY}.verifier.environment_mode` }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "separate");
    await user.click(screen.getByRole("button", { name: "Save as new version" }));

    expect(screen.queryByRole("button", { name: /^Edit / })).not.toBeInTheDocument();
    finish();
    expect(await screen.findByRole("button", { name: "Edit verifier.environment_mode" })).toBeInTheDocument();
  });

  it("drops an edit that puts the saved value back", async () => {
    stubSchema();
    const user = userEvent.setup();
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={vi.fn()} />,
      { wrapper: wrapper() },
    );

    await user.click(await screen.findByRole("button", { name: "Edit verifier.environment_mode" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "separate");
    expect(screen.getByText("1 change staged")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Edit verifier.environment_mode" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "shared");

    expect(screen.queryByText(/changes? staged/)).not.toBeInTheDocument();
  });

  it("offers no Edit for a step's name, which also names its folder", async () => {
    stubSchema();
    render(
      <TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" onSave={vi.fn()} />,
      { wrapper: wrapper() },
    );

    expect(await screen.findByRole("button", { name: "Edit verifier.environment_mode" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: `Edit steps.${SECURITY}.name` })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit task.name" })).not.toBeInTheDocument();
  });

  it("offers no Edit without a save path", async () => {
    stubSchema();
    render(<TaskTomlPanel taskToml={codeReviewTask.task_toml} config={config} verifierModes={verifierModes} devUserId="dev" />, {
      wrapper: wrapper(),
    });

    expect(await screen.findAllByText("shared")).not.toHaveLength(0);
    expect(screen.queryByRole("button", { name: /^Edit / })).not.toBeInTheDocument();
  });

  it("links to the draft when its own unsaved edits block the save", async () => {
    stubSchema();
    const user = userEvent.setup();
    const draftId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
    render(
      <TaskTomlPanel
        taskToml={codeReviewTask.task_toml}
        config={config}
        verifierModes={verifierModes}
        devUserId="dev"
        onSave={() => Promise.reject(new DraftHasChangesError(draftId))}
      />,
      { wrapper: wrapper() },
    );

    await user.click(await screen.findByRole("button", { name: `Edit steps.${VALIDATOR}.verifier.environment_mode` }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Environment mode" }), "shared");
    await user.click(screen.getByRole("button", { name: "Save as new version" }));

    expect(await screen.findByRole("link", { name: "Open the draft" })).toHaveAttribute("href", `/tasks/drafts/${draftId}`);
    expect(screen.getByText("1 change staged")).toBeInTheDocument();
  });
});

describe("ConfigSection in edit mode (the draft editor)", () => {
  const schema: AuthoringTaskSchema = {
    harborVersion: schemaWire.harbor_version,
    schemaVersion: schemaWire.schema_version,
    schemaDigest: schemaWire.schema_digest,
    root: schemaWire.root as unknown as Record<string, JsonValue>,
  };

  it("gives each step its own verifier fields and stages a compilable operation", async () => {
    const user = userEvent.setup();
    const onOperation = vi.fn();
    render(
      <ConfigSection
        schema={schema}
        fieldKey="steps"
        node={(schemaWire.root.properties as unknown as Record<string, Record<string, JsonValue>>).steps}
        config={config}
        onOperation={onOperation}
        defaultOpen
      />,
    );

    const modes = screen.getAllByRole("combobox", { name: "Environment mode" });
    expect(modes).toHaveLength(8);
    expect(modes[VALIDATOR]).toHaveValue("separate");
    expect(modes[SECURITY]).toHaveValue("");
    await user.selectOptions(modes[SECURITY], "shared");

    expect(onOperation).toHaveBeenCalledWith(
      { op: "set", path: ["steps", SECURITY, "verifier"], value: { environment_mode: "shared" } },
      { op: "set", path: ["steps", SECURITY, "verifier", "environment_mode"], value: "shared" },
    );
    expect(screen.getByText("Edit Steps as JSON")).toBeInTheDocument();
  });
});
