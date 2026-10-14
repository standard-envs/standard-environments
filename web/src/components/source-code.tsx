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

/** Highlight complete files so multiline strings retain their language context. */
export function SourceCode({
  content,
  path,
}: {
  content: string;
  path: string;
}) {
  const language = languages[path.split(".").pop() ?? ""];
  const highlighted = useMemo(
    () =>
      language
        ? hljs.highlight(content, { language, ignoreIllegals: true }).value
        : null,
    [content, language],
  );
  return (
    <div className="flex max-h-[75vh] overflow-auto font-mono text-[13px] leading-6">
      <div
        aria-hidden="true"
        className="sticky left-0 z-10 shrink-0 select-none border-r border-border bg-bg py-4 pr-3 pl-4 text-right text-faint"
      >
        {content.split("\n").map((_, index) => (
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
          {highlighted === null ? content : undefined}
        </code>
      </pre>
    </div>
  );
}
