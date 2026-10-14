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

it("counts tools and programs named like object properties", () => {
  const calls = [
    { function_name: "__proto__", arguments: {} }, { function_name: "toString", arguments: {} }, { function_name: "toString", arguments: {} },
    { function_name: "shell", arguments: { command: "constructor --flag" } },
    { function_name: "exec", arguments: { input: "tools.__proto__({}); tools.exec_command({cmd:\"toString x\"})" } },
  ];
  const { tools, commands } = toolUsage(calls);
  expect([Object.hasOwn(tools, "__proto__") && tools["__proto__"], tools.toString, tools.shell, tools.exec_command]).toEqual([2, 2, 1, 1]);
  expect([Object.hasOwn(commands, "constructor") && commands.constructor, commands.toString]).toEqual([1, 1]);
});
