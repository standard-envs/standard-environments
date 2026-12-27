import { describe, expect, it } from "vitest";

import { agentSettingOf, parseRefinementSettings } from "./refinement-client";

const WF = "f0000000-0000-4000-8000-000000000001";

/** Build one raw setting record in current service records-v1 shape. */
function rawSetting(name: string, type: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF,
    lane: null,
    name,
    type,
    label: name,
    help: `Help for ${name}.`,
    placeholder: null,
    choices: null,
    value: null,
    set: false,
    inherited_from: "default",
    withheld: null,
    ...over,
  };
}

describe("parseRefinementSettings and agentSettingOf", () => {
  it("keeps a cleared count of zero distinct from an absent answer and the original hint", () => {
    const parsed = parseRefinementSettings({
      format: 1,
      settings: [
        rawSetting("planners", "number", { value: 2, set: true, inherited_from: "workflow", placeholder: "1", cleared_value: 0 }),
        rawSetting("planners", "number", { lane: "web", value: 0, set: true, inherited_from: "lane", cleared_value: 2 }),
        rawSetting("builders", "number", { value: 0, set: true, placeholder: "0" }),
      ],
      setting_texts: [],
    }, "web");
    expect(parsed.workflow[0]).toMatchObject({ value: 2, placeholder: "1", clearedValue: 0 });
    expect(parsed.lane[0]).toMatchObject({ value: 0, placeholder: null, clearedValue: 2 });
    expect(parsed.workflow[1].clearedValue).toBeUndefined();
  });

  it("keeps the card readable without guessing a cleared count beyond integer precision", () => {
    const count = Number.MAX_SAFE_INTEGER + 1;
    const parsed = parseRefinementSettings({
      format: 1,
      settings: [
        rawSetting("builders", "number", { value: count, set: true, inherited_from: "workflow", cleared_value: 0 }),
        rawSetting("builders", "number", { lane: "web", value: 2, set: true, inherited_from: "lane", cleared_value: count }),
      ],
      setting_texts: [],
    }, "web");
    expect(parsed.workflow[0].clearedValue).toBe(0);
    expect(parsed.lane[0].value).toBe(2);
    expect(parsed.lane[0].clearedValue).toBeUndefined();
  });

  it("parses placeholder, setting_defaults, models[].added, and adapts split cli/model/effort records", () => {
    const payload = {
      format: 1,
      settings: [
        rawSetting("cli", "choice", {
          value: "codex",
          set: true,
          inherited_from: "workflow",
          choices: [
            { value: "claude", label: "Claude Code", models: [{ value: "claude-opus-5-5", efforts: ["high"] }] },
            {
              value: "codex",
              label: "Codex",
              models: [
                { value: "gpt-6.3-astra", efforts: ["low", "high", "xhigh"] },
                { value: "custom-codex", efforts: ["high"], added: true },
              ],
            },
          ],
        }),
        rawSetting("model", "model", { value: "custom-codex", set: true, inherited_from: "default" }),
        rawSetting("effort", "effort", { value: "high", set: true, inherited_from: "default" }),
        rawSetting("compact_at", "number", { value: 80, set: true, placeholder: "80" }),
        rawSetting("brief", "long_text", { set: true, placeholder: "Cleared, the brief goes back to the default." }),
        rawSetting("cli", "choice", {
          lane: "mac",
          value: "claude",
          set: true,
          inherited_from: "lane",
          choices: [
            { value: "claude", label: "Claude Code", models: [{ value: "claude-opus-5-5", efforts: ["high"] }] },
          ],
        }),
        rawSetting("model", "model", { lane: "mac", value: "claude-opus-5-5", set: true, inherited_from: "workflow" }),
        rawSetting("effort", "effort", { lane: "mac", value: "", set: false, inherited_from: "default" }),
      ],
      setting_texts: [{ lane: null, field: "notes", value: "Keep concise." }],
      setting_defaults: [{ field: "brief", value: "Synthetic owner default brief." }],
    };

    const parsed = parseRefinementSettings(payload, "mac");
    expect(parsed.workflow.find((each) => each.name === "compact_at")?.placeholder).toBe("80");
    expect(parsed.workflow.find((each) => each.name === "brief")?.defaultText).toBe("Synthetic owner default brief.");
    expect(parsed.workflow.find((each) => each.name === "cli")?.choices[1]?.models?.[1]?.added).toBe(true);
    expect(parsed.workflow.find((each) => each.name === "model")?.instead).toBeNull();

    const wfAgent = agentSettingOf(parsed.workflow);
    expect(wfAgent?.name).toBe("agent");
    expect(wfAgent?.type).toBe("agent");
    expect(wfAgent?.inheritedFrom).toBe("workflow");
    expect(wfAgent?.value).toEqual({ cli: "codex", model: "custom-codex", effort: "high" });

    const laneAgent = agentSettingOf(parsed.lane);
    expect(laneAgent?.inheritedFrom).toBe("lane");
    expect(laneAgent?.value).toEqual({ cli: "claude", model: "claude-opus-5-5", effort: "" });
  });

  it("preserves legacy combined type=agent records without rewriting them", () => {
    const parsed = parseRefinementSettings({
      format: 1,
      settings: [
        rawSetting("agent", "agent", {
          value: { cli: "claude", model: "claude-opus-5-5", effort: "high" },
          set: true,
          inherited_from: "workflow",
          choices: [{ value: "claude", label: "Claude Code", models: [{ value: "claude-opus-5-5", efforts: ["high"] }] }],
        }),
      ],
      setting_texts: [],
    });

    const combined = agentSettingOf(parsed.workflow);
    expect(combined?.name).toBe("agent");
    expect(combined?.type).toBe("agent");
    expect(combined?.inheritedFrom).toBe("workflow");
    expect(combined?.value).toEqual({ cli: "claude", model: "claude-opus-5-5", effort: "high" });
  });

  it("handles shared-reader answers without models or setting_defaults, and absent agent settings", () => {
    const shared = parseRefinementSettings({
      format: 1,
      settings: [
        rawSetting("cli", "choice", {
          value: "codex",
          set: true,
          inherited_from: "default",
          choices: [{ value: "codex", label: "Codex" }],
        }),
        rawSetting("model", "model", { value: "gpt-6.3-astra", set: true, inherited_from: "default" }),
        rawSetting("effort", "effort", { value: "", set: false, inherited_from: "default" }),
        rawSetting("brief", "long_text", { set: true }),
      ],
      setting_texts: [],
    });

    expect(shared.workflow.find((each) => each.name === "cli")?.choices[0]?.models).toBeUndefined();
    expect(shared.workflow.find((each) => each.name === "brief")?.defaultText).toBeNull();
    expect(agentSettingOf(shared.workflow)).toMatchObject({
      name: "agent",
      type: "agent",
      inheritedFrom: "default",
      value: { cli: "codex", model: "gpt-6.3-astra", effort: "" },
    });

    expect(agentSettingOf(undefined)).toBeUndefined();
    expect(agentSettingOf([])).toBeUndefined();
    expect(agentSettingOf(parseRefinementSettings({ format: 1, settings: [], setting_texts: [] }).workflow)).toBeUndefined();
  });

  it("preserves model.instead separately and uses it for the effective split agent without altering raw value or legacy", () => {
    const parsed = parseRefinementSettings(
      {
        format: 1,
        settings: [
          rawSetting("cli", "choice", {
            lane: "control-plane",
            value: "codex",
            set: true,
            inherited_from: "lane",
            choices: [
              { value: "claude", label: "Claude Code", models: [{ value: "claude-opus-5-5", efforts: ["high"] }] },
              { value: "codex", label: "Codex", models: [{ value: "gpt-6.3-astra", efforts: ["low", "high"] }] },
            ],
          }),
          rawSetting("model", "model", {
            lane: "control-plane",
            value: "opus",
            instead: "gpt-6.3-astra",
            set: true,
            inherited_from: "workflow",
          }),
          rawSetting("effort", "effort", {
            lane: "control-plane",
            value: "",
            set: false,
            inherited_from: "default",
          }),
        ],
        setting_texts: [],
      },
      "control-plane",
    );

    const modelRow = parsed.lane.find((each) => each.name === "model");
    expect(modelRow?.value).toBe("opus");
    expect(modelRow?.instead).toBe("gpt-6.3-astra");
    expect(agentSettingOf(parsed.lane)).toMatchObject({
      name: "agent",
      type: "agent",
      inheritedFrom: "lane",
      value: { cli: "codex", model: "gpt-6.3-astra", effort: "" },
    });
  });
});
