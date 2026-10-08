import { describe, expect, it } from "vitest";

import { csvRecords, parseCsv } from "./csv";

describe("parseCsv", () => {
  it("keeps commas, doubled quotes and newlines inside quoted fields", () => {
    expect(parseCsv('a,b\n"x, y","say ""hi""\nagain"\r\n')).toEqual([
      ["a", "b"],
      ["x, y", 'say "hi"\nagain'],
    ]);
  });

  it("reads a last row with no trailing newline and empty cells", () => {
    expect(parseCsv("a,b,c\n1,,3")).toEqual([["a", "b", "c"], ["1", "", "3"]]);
  });
});

describe("csvRecords", () => {
  it("drops a byte-order mark and blank lines", () => {
    expect(csvRecords("\uFEFFa,b\n\n1,2\n\n")).toEqual([{ a: "1", b: "2" }]);
  });

  it("keys each row by the header, as run-analysis's results.csv is read", () => {
    const text = "task_name,outcome,error_type\npinchbench/blog,scored,\npinchbench/gws,failed,infra_error\n";
    expect(csvRecords(text)).toEqual([
      { task_name: "pinchbench/blog", outcome: "scored", error_type: "" },
      { task_name: "pinchbench/gws", outcome: "failed", error_type: "infra_error" },
    ]);
  });
});
