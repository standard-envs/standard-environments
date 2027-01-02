import { readdirSync, readFileSync } from "node:fs";
import { join, sep } from "node:path";

import { fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
import ts from "typescript";
import { expect, it } from "vitest";

import { Button, buttonVariants } from "./button";

it("distinguishes a link, a disabled action and the form submitter without changing native behavior", () => {
  const submitter = createRef<HTMLButtonElement>();
  const submissions: string[] = [];
  render(
    <form onSubmit={/** Capture the action submitted by the browser. */ (event) => {
      event.preventDefault();
      submissions.push((event.nativeEvent as SubmitEvent).submitter!.id);
    }}>
      <a href="/settings" className={buttonVariants({ variant: "secondary", size: "sm" })}>Setup</a>
      <Button id="remove" variant="danger-soft" disabled>Remove</Button>
      <Button id="save" ref={submitter} variant="primary">Save</Button>
    </form>,
  );
  const link = screen.getByRole("link", { name: "Setup" });
  expect(link).toHaveClass("h-6", "rounded-full", "bg-action-soft", "text-action-soft-fg", "hover:bg-action-soft-hover");
  const remove = screen.getByRole("button", { name: "Remove" });
  expect(remove).toHaveClass("bg-danger-soft", "hover:bg-danger/10");
  expect(remove).toBeDisabled();
  const save = screen.getByRole("button", { name: "Save" });
  expect(save).toBe(submitter.current);
  expect(save).toHaveClass("h-7", "bg-accent", "hover:bg-accent-hover");
  for (const action of [link, remove, save]) {
    expect(action.className).not.toMatch(/\b(border|shadow|translate)-?/);
  }
  fireEvent.click(save);
  expect(submissions).toEqual(["save"]);
});

/** Find soft danger in literal props, conditional expressions and inline spreads. */
function hasSoftDanger(node: ts.Node): boolean {
  if (ts.isStringLiteralLike(node)) return node.text === "danger-soft";
  return ts.forEachChild(node, hasSoftDanger) === true;
}

it("reserves soft danger for confirmation openers and reversible repository unlinking", () => {
  const actions: string[] = [];
  for (const path of readdirSync("src", { recursive: true, encoding: "utf8" })) {
    if (!path.endsWith(".tsx") || /\.(test|spec)\.tsx$/.test(path)) continue;
    const source = readFileSync(join("src", path), "utf8");
    if (!source.includes("danger-soft")) continue;
    const file = ts.createSourceFile(path, source, ts.ScriptTarget.Latest);

    /** Identify the action as well as its file, since a confirmation often sits beside its opener. */
    function visit(node: ts.Node) {
      if (ts.isJsxAttributes(node)) {
        const soft = node.properties.some(/** Check direct and spread props. */ (prop) =>
          (ts.isJsxSpreadAttribute(prop) || prop.name.getText(file) === "variant") && hasSoftDanger(prop));
        if (soft) {
          const click = node.properties.find(/** Locate the click handler. */ (prop) =>
            ts.isJsxAttribute(prop) && prop.name.getText(file) === "onClick");
          const calls: string[] = [];
          /** Include each call so an immediate mutation cannot share an opener's exemption. */
          function collectCalls(child: ts.Node) {
            if (ts.isCallExpression(child)) calls.push(child.expression.getText(file));
            ts.forEachChild(child, collectCalls);
          }
          if (click) collectCalls(click);
          actions.push(`${path.split(sep).join("/")}: ${calls.join(", ")}`);
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(file);
  }

  expect(actions.sort()).toEqual([
    "app/(app)/settings/databases.tsx: go",
    "app/(app)/settings/failed-runs.tsx: setConfirming",
    "app/(app)/settings/gateway-call-records.tsx: request.reset, setConfirmGeneration",
    "app/(app)/tasks/edd/edd-repos-panel.tsx: setConfirming",
    "app/(app)/tasks/edd/edd-workspace.tsx: setDeleting",
    "app/(app)/tasks/eval-artifacts.tsx: open",
    "app/(app)/tasks/eval-planner/eval-planner-header.tsx: setConfirming",
    "components/workflow-database.tsx: go",
    "components/workflow-repository.tsx: submit",
  ]);
});
