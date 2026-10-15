"use client";

import { useMemo } from "react";
import hljs from "highlight.js/lib/core";
import python from "highlight.js/lib/languages/python";
import javascript from "highlight.js/lib/languages/javascript";
import typescript from "highlight.js/lib/languages/typescript";
import json from "highlight.js/lib/languages/json";
import bash from "highlight.js/lib/languages/bash";
import yaml from "highlight.js/lib/languages/yaml";
import rust from "highlight.js/lib/languages/rust";
import ini from "highlight.js/lib/languages/ini";

for (const [name, grammar] of Object.entries({
  python,
  javascript,
  typescript,
  json,
  bash,
  yaml,
  rust,
  ini,
}))
  hljs.registerLanguage(name, grammar);
const languages: Record<string, string> = {
  py: "python",
  js: "javascript",
  jsx: "javascript",
  ts: "typescript",
  tsx: "typescript",
  json: "json",
  sh: "bash",
  bash: "bash",
  yaml: "yaml",
  yml: "yaml",
  rs: "rust",
  toml: "ini",
  ini: "ini",
};

const MAX_PREVIEW_LINES = 2000;
const MAX_PREVIEW_CHARACTERS = 10_000;

/** Highlight a bounded source preview while retaining multiline language context. */
export function SourceCode({
  content,
  path,
}: {
  content: string;
  path: string;
}) {
  const characterLimited = content.length > MAX_PREVIEW_CHARACTERS;
  const lines = useMemo(
    /** Bound characters before splitting lines or highlighting the source. */
    () => content.slice(0, MAX_PREVIEW_CHARACTERS).split("\n", MAX_PREVIEW_LINES + 1),
    [content],
  );
  const truncated = characterLimited || lines.length > MAX_PREVIEW_LINES;
  const preview = lines.slice(0, MAX_PREVIEW_LINES).join("\n");
  const language = languages[path.split(".").pop() ?? ""];
  const highlighted = useMemo(
    /** Highlight the bounded preview when its language is known. */ () =>
      language
        ? hljs.highlight(preview, { language, ignoreIllegals: true }).value
        : null,
    [preview, language],
  );
  return (
    <>
      {truncated && (
        <p role="status" className="border-b border-border px-4 py-2 text-sm text-muted">
          {characterLimited
            ? "Preview limited to 10,000 characters and 2,000 lines. Use Raw / download for the full file."
            : "Preview limited to the first 2,000 lines. Use Raw / download for the full file."}
        </p>
      )}
      <div className="flex max-h-[75vh] overflow-auto font-mono text-[13px] leading-6">
        <div
          aria-hidden="true"
          className="sticky left-0 z-10 shrink-0 select-none border-r border-border bg-bg py-4 pr-3 pl-4 text-right text-faint"
        >
          {lines.slice(0, MAX_PREVIEW_LINES).map(/** Render a line anchor for each visible source line. */ (_, index) => (
            <a
              id={`L${index + 1}`}
              key={index}
              href={`#L${index + 1}`}
              className="block"
            >
              {index + 1}
            </a>
          ))}
        </div>
        <pre className="m-0 min-w-max p-4">
          <code
            className="harness-code"
            {...(highlighted === null
              ? {}
              : { dangerouslySetInnerHTML: { __html: highlighted } })}
          >
            {highlighted === null ? preview : undefined}
          </code>
        </pre>
      </div>
    </>
  );
}
