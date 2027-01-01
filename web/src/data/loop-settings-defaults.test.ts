import { describe, expect, it } from "vitest";

import { DEFAULT_LOOP_SETTINGS } from "./loop-settings-defaults";

const EXPECTED_LINEAR_HELP =
  "Use uppercase issue IDs (such as STA-123) or direct HTTPS issue links from linear.app. Replace saved project links with issue references. Leave query strings and fragments off issue links.";
const EXPECTED_LINEAR_TOOLS_HELP =
  "Use the workflow owner's personal Linear connection for refinement. Planners can read, create or update issues and post comments. Builders can read. Off by default.";

describe("DEFAULT_LOOP_SETTINGS", () => {
  it("includes linear_tools defaulting to off and updated linear help for workflow and lane", () => {
    const workflowLinear = DEFAULT_LOOP_SETTINGS.workflow.find((setting) => setting.name === "linear");
    const laneLinear = DEFAULT_LOOP_SETTINGS.lane.find((setting) => setting.name === "linear");
    const workflowTools = DEFAULT_LOOP_SETTINGS.workflow.find((setting) => setting.name === "linear_tools");
    const laneTools = DEFAULT_LOOP_SETTINGS.lane.find((setting) => setting.name === "linear_tools");

    expect(workflowLinear).toMatchObject({
      help: EXPECTED_LINEAR_HELP,
      placeholder: "STA-123 or a direct HTTPS issue link",
    });
    expect(laneLinear).toMatchObject({
      help: EXPECTED_LINEAR_HELP,
      placeholder: null,
    });

    for (const entry of [workflowTools, laneTools]) {
      expect(entry).toMatchObject({
        name: "linear_tools",
        type: "choice",
        label: "Linear tools",
        help: EXPECTED_LINEAR_TOOLS_HELP,
        placeholder: null,
        choices: [
          { value: "off", label: "Off" },
          { value: "on", label: "On" },
        ],
        value: "off",
        set: true,
        inheritedFrom: "default",
        withheld: null,
      });
    }
  });
});
