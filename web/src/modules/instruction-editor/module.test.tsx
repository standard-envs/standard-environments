import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import * as fixtures from "@/data/fixtures";
import type { ModuleCapabilities } from "../types";

import { instructionEditorConfigSchema } from "./manifest";
import InstructionEditor from "./module";

const CAPS: ModuleCapabilities = { canWrite: true, canReview: false, isAdmin: false, isOwner: false };

describe("InstructionEditor unsaved navigation guard", () => {
  it("shares only the narrow authoring document contract", () => {
    render(
      <InstructionEditor
        instanceId="instruction"
        config={instructionEditorConfigSchema.parse({})}
        data={{ authoringDocument: { instruction: "Narrow instruction" } }}
        actions={{
          "authoringDocument.setInstruction": vi.fn(async () => {}),
        }}
        capabilities={CAPS}
      />,
    );

    expect(screen.getByRole("textbox")).toHaveValue("Narrow instruction");
  });

  it("prevents browser navigation while edited text has not reached the server", async () => {
    const user = userEvent.setup();
    render(
      <InstructionEditor
        instanceId="instruction"
        config={instructionEditorConfigSchema.parse({})}
        data={{ authoringDocument: { instruction: fixtures.task.instruction } }}
        actions={{ "authoringDocument.setInstruction": vi.fn(async () => {}) }}
        capabilities={CAPS}
      />,
    );
    const editor = screen.getByRole("textbox");
    await user.type(editor, " unsaved");

    const navigation = new Event("beforeunload", { cancelable: true });
    fireEvent(window, navigation);

    expect(navigation.defaultPrevented).toBe(true);
  });

  it("keeps guarding a newer edit when an older save finishes later", async () => {
    const user = userEvent.setup();
    let finishFirstSave: (() => void) | undefined;
    const save = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishFirstSave = resolve;
        }),
    );
    render(
      <InstructionEditor
        instanceId="instruction"
        config={instructionEditorConfigSchema.parse({})}
        data={{ authoringDocument: { instruction: fixtures.task.instruction } }}
        actions={{ "authoringDocument.setInstruction": save }}
        capabilities={CAPS}
      />,
    );
    const editor = screen.getByRole("textbox");
    await user.type(editor, " first");
    await user.click(screen.getByRole("button", { name: "Save now" }));
    await user.type(editor, " second");
    await act(async () => {
      finishFirstSave?.();
      await Promise.resolve();
    });
    expect(screen.getByText("unsaved")).toBeInTheDocument();

    const navigation = new Event("beforeunload", { cancelable: true });
    fireEvent(window, navigation);

    expect(navigation.defaultPrevented).toBe(true);
    expect(editor).toHaveValue(`${fixtures.task.instruction} first second`);
  });
});
