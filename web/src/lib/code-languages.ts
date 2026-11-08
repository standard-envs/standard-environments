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

/** One language the app can show: its label, its window, and how it is colored. */
export type CodeLanguage = {
  id: string;
  name: string;
  chrome: "terminal" | "file";
  grammar?: LanguageFn;
  aliases?: readonly string[];
  extensions?: readonly string[];
};

/** Every language the app shows, one row each; a new language is a new row. */
const CODE_LANGUAGES: readonly CodeLanguage[] = [
  { id: "text", name: "Text", chrome: "file" },
  { id: "bash", name: "Bash", chrome: "terminal", grammar: bash, aliases: ["sh", "shell", "zsh"], extensions: ["sh", "bash"] },
  { id: "console", name: "Terminal", chrome: "terminal" },
  { id: "python", name: "Python", chrome: "file", grammar: python, aliases: ["py"], extensions: ["py"] },
  { id: "javascript", name: "JavaScript", chrome: "file", grammar: javascript, aliases: ["js", "jsx"], extensions: ["js", "jsx"] },
  { id: "typescript", name: "TypeScript", chrome: "file", grammar: typescript, aliases: ["ts", "tsx"], extensions: ["ts", "tsx"] },
  { id: "json", name: "JSON", chrome: "file", grammar: json, extensions: ["json"] },
  { id: "yaml", name: "YAML", chrome: "file", grammar: yaml, aliases: ["yml"], extensions: ["yaml", "yml"] },
  { id: "rust", name: "Rust", chrome: "file", grammar: rust, aliases: ["rs"], extensions: ["rs"] },
  { id: "toml", name: "TOML", chrome: "file", grammar: ini, extensions: ["toml"] },
  { id: "ini", name: "INI", chrome: "file", grammar: ini, extensions: ["ini"] },
  { id: "markdown", name: "Markdown", chrome: "file", grammar: markdown, aliases: ["md"] },
  { id: "dockerfile", name: "Dockerfile", chrome: "file", grammar: dockerfile, aliases: ["docker"] },
  { id: "mermaid", name: "Mermaid diagram", chrome: "file" },
];

for (const language of CODE_LANGUAGES) if (language.grammar) hljs.registerLanguage(language.id, language.grammar);

/** Find a language by its stored ID or one of its aliases. */
export function codeLanguage(value: unknown): CodeLanguage | undefined {
  return CODE_LANGUAGES.find(/** Match the ID or an alias. */ (language) => language.id === value || language.aliases?.includes(String(value)));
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
