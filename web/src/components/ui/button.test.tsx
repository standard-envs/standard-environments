import { fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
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
  expect(link).toHaveClass("h-6", "rounded-full", "bg-default", "text-accent");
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
