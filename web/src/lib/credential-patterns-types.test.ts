import { readFileSync } from "node:fs";

import ts from "typescript";
import { describe, expect, it } from "vitest";

// Relative to web/, where vitest.config.mts runs every suite.
const SOURCE = "src/lib/credential-patterns.mjs";
const DECLARATIONS = "src/lib/credential-patterns.d.mts";

/** The declarations tsc emits for the module, which are the types web's allowJs infers. */
function emitted(): string {
  let text = "";
  const program = ts.createProgram([SOURCE], {
    allowJs: true,
    declaration: true,
    emitDeclarationOnly: true,
    module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    resolveJsonModule: true,
    target: ts.ScriptTarget.ES2022,
    skipLibCheck: true,
  });
  program.emit(undefined, /** Keep the module's declarations instead of writing them. */ (name, data) => {
    if (name.endsWith("credential-patterns.d.mts")) text = data;
  });
  return text;
}

describe("credential-patterns.d.mts", () => {
  it("is what tsc emits from credential-patterns.mjs, below its header", () => {
    const fresh = emitted();
    const committed = readFileSync(DECLARATIONS, "utf8").replace(/^(?:\/\/.*\n)+/, "");

    expect(fresh).toContain("export function redactSecrets");
    expect(committed).toBe(fresh);
  });
});
