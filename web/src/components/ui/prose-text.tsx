"use client";

import { memo, useMemo } from "react";

import { Markdown } from "@/components/ui/markdown";
import { redactSecrets } from "@/lib/atif";
import { PROSE_MARKDOWN_MAX_CHARS } from "@/lib/prose";

/** The text a mounted row shows, credential-shaped spans masked.
 * Masking keeps the length and runs only when a body mounts. */
export function useRedacted(text: string): string {
  // Synchronous on purpose: it runs once when a row opens (1.7 s measured for a 25 MB result);
  // chunking would mount unmasked text or need a second render path. Collapsed rows never pay it.
  return useMemo(() => redactSecrets(text), [text]);
}

/** Agent prose, masked when mounted: markdown, or plain text in a scrolling box when long.
 * A transcript can be someone else's text, so no image is loaded from where it points. */
export const ProseText = memo(function ProseText({ text }: { text: string }) {
  const shown = useRedacted(text);
  if (shown.length <= PROSE_MARKDOWN_MAX_CHARS) return <Markdown images={false}>{shown}</Markdown>;
  return (
    <pre className="max-h-[40em] overflow-auto whitespace-pre-wrap break-words font-mono text-[12px] leading-[1.6]">
      {shown}
    </pre>
  );
});
