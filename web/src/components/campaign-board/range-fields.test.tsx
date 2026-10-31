import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";

import type { CampaignRange } from "@/lib/campaign-range";

import { CampaignRangeFields } from "./range-fields";

/** The fields holding their own range, as a form does. */
function Fields({ start }: { start: CampaignRange }) {
  const [range, setRange] = useState(start);
  return <CampaignRangeFields range={range} taskTotal={1000} tiles={[]} onChange={setRange} />;
}

/** The range the fields hold once focus has left them. */
function held() {
  return {
    first: (screen.getByRole("spinbutton", { name: "From" }) as HTMLInputElement).value,
    last: (screen.getByRole("spinbutton", { name: "To" }) as HTMLInputElement).value,
    status: screen.getByRole("status").textContent,
  };
}

describe("typing a range", () => {
  it("keeps From while a typed To passes through smaller numbers", async () => {
    render(<Fields start={{ first: 100, last: 100 }} />);
    const user = userEvent.setup();
    const to = screen.getByRole("spinbutton", { name: "To" });

    await user.clear(to);
    await user.type(to, "110");
    await user.tab();

    expect(held()).toEqual({ first: "100", last: "110", status: "11 of 11 open" });
  });

  it("keeps To while a typed From overshoots it and comes back", async () => {
    render(<Fields start={{ first: 1, last: 110 }} />);
    const user = userEvent.setup();
    const from = screen.getByRole("spinbutton", { name: "From" });

    await user.clear(from);
    await user.type(from, "500{Backspace}");
    await user.tab();

    expect(held()).toEqual({ first: "50", last: "110", status: "61 of 61 open" });
  });

  it("settles a bound past the other on leaving, to one task", async () => {
    render(<Fields start={{ first: 100, last: 110 }} />);
    const user = userEvent.setup();
    const to = screen.getByRole("spinbutton", { name: "To" });

    await user.clear(to);
    await user.type(to, "5");
    await user.tab();

    expect(held()).toEqual({ first: "5", last: "5", status: "1 of 1 open" });
  });

  it("restores a field left empty", async () => {
    render(<Fields start={{ first: 100, last: 110 }} />);
    const user = userEvent.setup();

    await user.clear(screen.getByRole("spinbutton", { name: "To" }));
    await user.tab();

    expect(held()).toEqual({ first: "100", last: "110", status: "11 of 11 open" });
  });
});
