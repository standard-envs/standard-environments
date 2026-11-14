import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { FieldHelp } from "./field-help";

/** Whether the help card is displayed. */
const shown = () => screen.getByRole("tooltip").classList.contains("block");

describe("FieldHelp", () => {
  it("states what a field does, what to enter and any caveat", () => {
    render(
      <FieldHelp
        label="Top-k"
        what="Keep only this many likeliest tokens."
        enter="a whole number, 0 or more"
        note="Not applied for Claude Code."
      />,
    );
    const button = screen.getByRole("button", { name: "About Top-k" });
    const tip = screen.getByRole("tooltip");
    expect(button.getAttribute("aria-describedby")).toBe(tip.id);
    expect(tip.textContent).toContain("Keep only this many likeliest tokens.");
    expect(tip.textContent).toContain("a whole number, 0 or more");
    expect(tip.textContent).toContain("Not applied for Claude Code.");
  });

  it("leaves out the Enter line when there is nothing to type", () => {
    render(<FieldHelp label="Pass line" what="The reward a task needs to count as solved." />);
    const tip = screen.getByRole("tooltip");
    expect(tip.textContent).toContain("The reward a task needs to count as solved.");
    expect(tip.textContent).not.toContain("Enter");
  });

  it("pins open on click and closes on Escape or blur", () => {
    render(<FieldHelp label="Lanes" what="Requests served at once." enter="1 to 64" />);
    const button = screen.getByRole("button", { name: "About Lanes" });
    expect(button.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(button);
    expect(button.getAttribute("aria-expanded")).toBe("true");
    fireEvent.keyDown(button, { key: "Escape" });
    expect(button.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(button);
    fireEvent.blur(button);
    expect(button.getAttribute("aria-expanded")).toBe("false");
  });

  it("takes focus on click, so a click elsewhere closes it where clicks do not focus buttons", () => {
    render(<FieldHelp label="Lanes" what="Requests served at once." enter="1 to 64" />);
    const button = screen.getByRole("button", { name: "About Lanes" });
    fireEvent.click(button);
    expect(document.activeElement).toBe(button);
  });

  it("hides the card on a second click while the button keeps focus and the pointer stays", () => {
    render(<FieldHelp label="Lanes" what="Requests served at once." enter="1 to 64" />);
    const button = screen.getByRole("button", { name: "About Lanes" });
    fireEvent.mouseEnter(button);
    expect(shown()).toBe(true);
    fireEvent.click(button);
    expect(shown()).toBe(true);
    fireEvent.click(button);
    expect(shown()).toBe(false);
    expect(document.activeElement).toBe(button);
  });

  it("hides a hovered card on Escape, and a new hover shows it again", () => {
    render(<FieldHelp label="Lanes" what="Requests served at once." enter="1 to 64" />);
    const button = screen.getByRole("button", { name: "About Lanes" });
    fireEvent.mouseEnter(button);
    expect(shown()).toBe(true);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(shown()).toBe(false);
    fireEvent.mouseLeave(button);
    fireEvent.mouseEnter(button);
    expect(shown()).toBe(true);
  });

  it("hides a focused card on Escape without moving focus, and stays hidden after a hover passes", () => {
    render(<FieldHelp label="Lanes" what="Requests served at once." enter="1 to 64" />);
    const button = screen.getByRole("button", { name: "About Lanes" });
    fireEvent.focus(button);
    expect(shown()).toBe(true);
    fireEvent.keyDown(button, { key: "Escape" });
    expect(shown()).toBe(false);
    fireEvent.mouseEnter(button);
    fireEvent.mouseLeave(button);
    expect(shown()).toBe(false);
    fireEvent.blur(button);
    fireEvent.focus(button);
    expect(shown()).toBe(true);
  });

  it("leaves no gap between the button and the card for the pointer to fall through", () => {
    render(<FieldHelp label="Lanes" what="Requests served at once." enter="1 to 64" />);
    const card = screen.getByRole("tooltip");
    expect(card.className).not.toMatch(/(^|\s)m[ty]?-/);
    expect(card.classList.contains("pt-1")).toBe(true);
  });

  it("lines the card up with the side it is told to", () => {
    const { rerender } = render(<FieldHelp label="Lanes" what="w" enter="e" />);
    expect(screen.getByRole("tooltip").className).toContain("left-0");
    rerender(<FieldHelp label="Lanes" what="w" enter="e" align="right" />);
    expect(screen.getByRole("tooltip").className).toContain("right-0");
  });
});
