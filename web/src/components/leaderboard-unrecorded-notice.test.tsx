import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { unrecordedFromWire, unrecordedReasonCountWireSchema } from "@/lib/leaderboard-unrecorded";

import { LeaderboardUnrecordedNotice } from "./leaderboard-unrecorded-notice";

/** The notice renders nothing when there is no reason to name. */
it("renders nothing when every trial has a record", () => {
  const { container } = render(<LeaderboardUnrecordedNotice reasons={[]} />);

  expect(container).toBeEmptyDOMElement();
});

/** Each reason shows with its trial count as a plain status line. */
it("names each reason with its trial count as a status notice, never a control", () => {
  // UnrecordedReasonCountRead rows, as `UnrecordedReasonCountRead.listed` orders them.
  const reasons = unrecordedFromWire([
    { reason: "judge_model_unnamed", text: "The judge's model was left to its CLI and never named.", count: 2 },
    { reason: null, text: "No reason was stored.", count: 1 },
  ].map((row) => unrecordedReasonCountWireSchema.parse(row)));
  render(<LeaderboardUnrecordedNotice reasons={reasons} />);

  const notice = screen.getByText(/^Not on the leaderboard:/);
  expect(notice).toHaveTextContent(
    "Not on the leaderboard: The judge's model was left to its CLI and never named. (2 trials) No reason was stored. (1 trial)",
  );
  expect(notice).toHaveClass("text-warn");
  // A static notice: one live region per table row would read them all aloud at once.
  expect(notice).not.toHaveAttribute("role");
  expect(notice).not.toHaveAttribute("aria-label");
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("link")).toBeNull();
});

/** One trial's own reason shows without a count. */
it("leaves the count out for one trial's own reason", () => {
  render(<LeaderboardUnrecordedNotice reasons={[{ reason: "cli_version_missing", text: "The CLI or its version was not recorded." }]} />);

  expect(screen.getByText(/^Not on the leaderboard:/)).toHaveTextContent(
    "Not on the leaderboard: The CLI or its version was not recorded.",
  );
});
