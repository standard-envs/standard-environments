import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { HarnessVersionPicker } from "./harness-version-picker";

const versions = {
  versions: ["0.156.1", "0.155.0"],
  newestVersion: "0.156.1",
  syncedAt: "2026-09-23T20:00:00Z",
};

describe("HarnessVersionPicker", () => {
  it.each([
    ["campaign", "Enter a cataloged release to start the campaign."],
    ["comparison", "Enter a cataloged release for this comparison card."],
  ] as const)(
    "describes the required release on a blank %s card",
    /** Focusing the input exposes the hint for the current launch context. */
    (context, hint) => {
      render(
        <HarnessVersionPicker
          harness="codex"
          versions={{ versions: [], newestVersion: null, syncedAt: null }}
          value={undefined}
          pinRequiredFor={context}
          onChange={vi.fn()}
        />,
      );
      expect(screen.getByRole("combobox", { name: "codex version" })).toHaveAccessibleDescription(hint);
    },
  );

  it("keeps a recorded release editable when every live suggestion is gone", async () => {
    const change = vi.fn();
    const user = userEvent.setup();
    render(<HarnessVersionPicker harness="codex" versions={{ versions: [], newestVersion: null, syncedAt: null }} value="0.140.0" onChange={change} />);
    const input = screen.getByRole("combobox", { name: "codex version" });
    expect(input).toHaveValue("0.140.0");
    await user.clear(input);
    await user.type(input, "0.141.0");
    await user.keyboard("{Enter}");
    expect(change).toHaveBeenCalledExactlyOnceWith("0.141.0");
  });

  it("keeps a recorded pin when the live catalog no longer suggests it", async () => {
    const change = vi.fn();
    const user = userEvent.setup();
    render(
      <HarnessVersionPicker
        harness="codex"
        versions={versions}
        value="0.140.0"
        onChange={change}
      />,
    );

    const input = screen.getByRole("combobox", { name: "codex version" });
    expect(input).toHaveValue("0.140.0");
    await user.click(input);
    await user.tab();
    expect(change).not.toHaveBeenCalled();
  });

  it("clears the explicit pin and leaves the newest release as the default", async () => {
    const change = vi.fn();
    const user = userEvent.setup();
    const { rerender } = render(
      <HarnessVersionPicker harness="codex" versions={versions} value="0.155.0" onChange={change} />,
    );
    const input = screen.getByRole("combobox", { name: "codex version" });
    await user.clear(input);
    await user.keyboard("{Enter}");

    expect(change).toHaveBeenCalledExactlyOnceWith(undefined);
    rerender(<HarnessVersionPicker harness="codex" versions={versions} value={undefined} onChange={change} />);
    expect(input).toHaveValue("0.156.1");
  });
});
