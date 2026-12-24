"use client";

import { useMemo } from "react";
import { codeLanguageForPath, highlightCode } from "@/lib/code-languages";

const MAX_PREVIEW_LINES = 2000;
const MAX_PREVIEW_CHARACTERS = 10_000;

/** Highlight a bounded source preview while retaining multiline language context. */
export function SourceCode({
  content,
  path,
  download = true,
}: {
  content: string;
  path: string;
  /** Whether a "Raw / download" button is there for a cut preview to point at. */
  download?: boolean;
}) {
  const characterLimited = content.length > MAX_PREVIEW_CHARACTERS;
  const lines = useMemo(
    /** Bound characters before splitting lines or highlighting the source. */
    () => content.slice(0, MAX_PREVIEW_CHARACTERS).split("\n", MAX_PREVIEW_LINES + 1),
    [content],
  );
  const truncated = characterLimited || lines.length > MAX_PREVIEW_LINES;
  const preview = lines.slice(0, MAX_PREVIEW_LINES).join("\n");
  const language = codeLanguageForPath(path)?.id;
  const highlighted = useMemo(
    /** Highlight the bounded preview when its language is known. */ () =>
      language ? highlightCode(preview, language) : null,
    [preview, language],
  );
  return (
    <>
      {truncated && (
        <p role="status" className="border-b border-border px-4 py-2 text-sm text-muted">
          {characterLimited
            ? "Preview limited to 10,000 characters and 2,000 lines."
            : "Preview limited to the first 2,000 lines."}
          {download ? " Use Raw / download for the full file." : null}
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
