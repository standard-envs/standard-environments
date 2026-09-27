import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { HarnessVersionPicker } from "./harness-version-picker";

const versions = {
  versions: ["0.156.1", "0.155.0"],
  newestVersion: "0.156.1",
  syncedAt: "2026-09-23T20:00:00Z",
};

describe("HarnessVersionPicker", () => {
  it("still shows a pick that aged out of the roster window (code review, PR 499)", () => {
    render(
      <HarnessVersionPicker
        harness="codex"
        index={0}
        versions={versions}
        value="0.140.0"
        onChange={() => undefined}
      />,
    );

    const select = screen.getByRole("combobox", { name: "codex version" });
    expect(select).toHaveValue("0.140.0");
    expect(screen.getByRole("option", { name: "0.140.0 (older than the list)" })).toBeInTheDocument();
  });
});
