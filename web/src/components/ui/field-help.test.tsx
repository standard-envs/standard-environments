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
});
