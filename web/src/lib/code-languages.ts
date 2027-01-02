import hljs from "highlight.js/lib/core";
import type { LanguageFn } from "highlight.js";
import bash from "highlight.js/lib/languages/bash";
import dockerfile from "highlight.js/lib/languages/dockerfile";
import ini from "highlight.js/lib/languages/ini";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import markdown from "highlight.js/lib/languages/markdown";
import python from "highlight.js/lib/languages/python";
import rust from "highlight.js/lib/languages/rust";
import typescript from "highlight.js/lib/languages/typescript";
import yaml from "highlight.js/lib/languages/yaml";
import { CODE_LANGUAGE_METADATA, codeLanguageMetadata, type CodeLanguageMetadata } from "./code-language-metadata";

/** A language's display metadata and optional syntax grammar. */
export type CodeLanguage = CodeLanguageMetadata & { grammar?: LanguageFn };

const GRAMMARS: Record<string, LanguageFn> = {
  bash, python, javascript, typescript, json, yaml, rust, toml: ini, ini, markdown, dockerfile,
};

const CODE_LANGUAGES: readonly CodeLanguage[] = CODE_LANGUAGE_METADATA.map(
  /** Attach grammars to the shared display metadata. */
  (language) => ({ ...language, grammar: GRAMMARS[language.id] }),
);

for (const language of CODE_LANGUAGES) if (language.grammar) hljs.registerLanguage(language.id, language.grammar);

/** Find a language by its stored ID or one of its aliases. */
export function codeLanguage(value: unknown): CodeLanguage | undefined {
  const metadata = codeLanguageMetadata(value);
  return CODE_LANGUAGES.find(/** Match the registered language. */ (language) => language.id === metadata?.id);
}

/** Find the language a file's extension names. */
export function codeLanguageForPath(path: string): CodeLanguage | undefined {
  const extension = path.split(".").pop() ?? "";
  return CODE_LANGUAGES.find(/** Match this extension. */ (language) => language.extensions?.includes(extension));
}

/** Color source as HTML, or return null when the language has no grammar. */
export function highlightCode(source: string, value: unknown): string | null {
  const language = codeLanguage(value);
  return language?.grammar ? hljs.highlight(source, { language: language.id, ignoreIllegals: true }).value : null;
}

/** The language menu the documentation editor offers. */
export const EDITOR_CODE_LANGUAGES = Object.fromEntries(
  CODE_LANGUAGES.map(/** Shape one row for the editor. */ (language) => [language.id, { name: language.name, aliases: language.aliases ? [...language.aliases] : undefined }]),
);
