import ts from "typescript";
import { describe, expect, it } from "vitest";

// Relative to web/, where vitest.config.mts runs every suite.
const SOURCE = "src/lib/credential-patterns.mjs";

// The lines this test writes above tsc's output in credential-patterns.d.mts.
const HEADER = [
  "// Written by credential-patterns-types.test.ts from tsc's declarations for the .mjs; do not edit.",
  "// Regenerate from web/ with `pnpm exec vitest run src/lib/credential-patterns-types.test.ts -u`.",
  "// Review (pre-push), shown invalid: `key?: null`, `onPrepare?: null` and the `any`s are what web",
  "// already infers from the .mjs on main (same TS2345 and TS2322); typing the .mjs is another change.",
  "",
].join("\n");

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

describe("credential-patterns.d.mts", /** Hold the committed declarations to the .mjs. */ () => {
  it("is what tsc emits from credential-patterns.mjs, below its header", /** Emit and compare. */ async () => {
    const fresh = emitted();

    expect(fresh).toContain("export function redactSecrets");
    await expect(HEADER + fresh).toMatchFileSnapshot("./credential-patterns.d.mts");
  });
});
