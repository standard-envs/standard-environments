import { resolve } from "node:path";
import ts from "typescript";
import { expect, it } from "vitest";

it("type-checks a Hub extension with a docs Follow key", /** Compile the composed section registry. */ () => {
  const extension = resolve("src/app/(app)/tasks/tasks-extensions.ts");
  const fixture = `
    import type { TasksSectionMeta } from "./tasks-sections";
    export const EXTRA_TASKS_SECTIONS = [
      { id: "sandboxes", label: "Agent Control Plane", audience: "owner", docsFollowTarget: "sandboxes-home" },
    ] as const satisfies readonly TasksSectionMeta[];
    // @ts-expect-error A misspelled key must stay outside the registry.
    const typo: TasksSectionMeta["docsFollowTarget"] = "sandboxes-hmoe";
  `;
  const options: ts.CompilerOptions = {
    strict: true,
    lib: ["lib.es2022.d.ts"],
    target: ts.ScriptTarget.ES2022,
    module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    paths: { "@/*": [resolve("src/*")] },
    types: [],
  };
  const host = ts.createCompilerHost(options);
  const readFile = host.readFile;
  host.readFile = /** Replace the empty public extension at compile time. */ (file) =>
    file === extension ? fixture : readFile(file);

  const program = ts.createProgram([resolve("src/lib/docs-targets.ts")], options, host);
  const source = program.getSourceFile(extension);
  expect(source?.text).toBe(fixture);
  const errors = ts.getPreEmitDiagnostics(program, source);
  expect(errors.map(/** Identify type errors. */ ({ code, messageText }) => ({ code, messageText }))).toEqual([]);
});
