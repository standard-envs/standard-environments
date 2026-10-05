import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { FieldHelp } from "./field-help";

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

  it("gives up focus on Escape, since the card stays shown while the button has it", () => {
    render(<FieldHelp label="Lanes" what="Requests served at once." enter="1 to 64" />);
    const button = screen.getByRole("button", { name: "About Lanes" });
    fireEvent.click(button);
    fireEvent.keyDown(button, { key: "Escape" });
    expect(document.activeElement).not.toBe(button);
    expect(button.getAttribute("aria-expanded")).toBe("false");
  });

  it("lines the card up with the side it is told to", () => {
    const { rerender } = render(<FieldHelp label="Lanes" what="w" enter="e" />);
    expect(screen.getByRole("tooltip").className).toContain("left-0");
    rerender(<FieldHelp label="Lanes" what="w" enter="e" align="right" />);
    expect(screen.getByRole("tooltip").className).toContain("right-0");
  });
});
