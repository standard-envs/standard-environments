import { expect, it } from "vitest";
import cases from "../../../packages/plugins/run-analysis/tests/fixtures/tool_usage.json";
import { shellProgram, toolUsage } from "./tool-activity";

it.each(cases)("shares the extractor tool contract: $name", (example) => {
  expect(toolUsage(example.calls)).toEqual(example.expected);
});

it("cannot exhaust the stack on a deeply nested command array", () => {
  const call = { function_name: "exec", arguments: { input: `tools.exec_command({cmd:${"[".repeat(50000)}})` } };
  expect(toolUsage([call])).toEqual({ tools: { exec_command: 1 }, commands: {} });
});

it.each([
  ["cd repo && git status", "git"],
  ["cd repo; cd src", "cd"],
  ["FOO=1 BAR=2 node index.js", "node"],
  ["timeout 30 npm test | tail -5", "npm"],
  ["", null],
])("names the program %s runs", (line, program) => {
  expect(shellProgram(line)).toBe(program);
});
