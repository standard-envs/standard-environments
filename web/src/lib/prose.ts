// Markdown mounts in 22 s at 500 KB vs 0.4 s at 5 MB as plain text (Chrome, dev
// build); longer prose is shown whole as plain text.
export const PROSE_MARKDOWN_MAX_CHARS = 64 * 1024;
