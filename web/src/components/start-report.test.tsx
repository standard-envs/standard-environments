/** STA-1574: a run's start, part by part, with the last lines of what failed. */

import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { startWireSchema } from "@/data/start-report";

import { StartReport } from "./start-report";

/** A start as the API's gate answer carries it, every part failed once. */
const WIRE = {
  containers: [
    { service: "main", state: "running", health: "healthy", exit_code: 0, up: true, grader: false, log: [] },
    { service: "world", state: "exited", health: "", exit_code: 3, up: false, grader: false, log: ["no licence file"] },
  ],
  startup: { passed: false, error: "Command timed out after 30 seconds", log: ["waiting for the server"] },
  collectors: [{ service: "world", command: "cp /out /logs", exit_code: 1, error: null, log: ["cp: denied"] }],
  missing_files: ["/app/report.md"],
};

/** One named part of the report on screen. */
function part(name: string) {
  return within(screen.getByRole("region", { name }));
}

describe("StartReport", () => {
  it("says which part failed and shows that part's last lines", () => {
    render(<StartReport start={startWireSchema.parse(WIRE)} />);

    expect(part("Containers").getByText("healthy")).toBeTruthy();
    expect(part("Containers").getByText("exited, exit 3")).toBeTruthy();
    expect(part("Containers").getByText("no licence file")).toBeTruthy();
    expect(part("Before the agents").getByText("Command timed out after 30 seconds")).toBeTruthy();
    expect(part("Before the agents").getByText("waiting for the server")).toBeTruthy();
    expect(part("Files for the grader").getByText("exit 1")).toBeTruthy();
    expect(part("Files for the grader").getByText("/app/report.md")).toBeTruthy();
    expect(part("Files for the grader").getByText("cp: denied")).toBeTruthy();
  });

  it("calls a one-shot container that exited cleanly finished, whatever health it kept", () => {
    const done = { ...WIRE.containers[0], service: "seed", state: "exited", health: "healthy" };
    render(<StartReport start={startWireSchema.parse({ ...WIRE, containers: [done] })} />);

    expect(part("Containers").getByText("finished")).toBeTruthy();
  });

  it("says a collector with neither exit code nor error failed, as another person reads it", () => {
    const masked = { ...WIRE.collectors[0], exit_code: null, error: null, log: [] };
    render(<StartReport start={startWireSchema.parse({ ...WIRE, collectors: [masked] })} />);

    expect(part("Files for the grader").getByText("failed")).toBeTruthy();
  });

  it("shows no output under a part that worked and says when nothing was recorded", () => {
    const worked = {
      ...WIRE,
      containers: [],
      startup: { passed: true, error: null, log: ["server is up"] },
      collectors: [],
      missing_files: [],
    };
    render(<StartReport start={startWireSchema.parse(worked)} />);

    expect(part("Before the agents").getByText("passed")).toBeTruthy();
    expect(screen.queryByText("server is up")).toBeNull();
    expect(part("Containers").getByText("Nothing recorded")).toBeTruthy();
    expect(part("Files for the grader").getByText("Nothing recorded")).toBeTruthy();
  });
});
