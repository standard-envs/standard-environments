/** A language's label, window kind and recognized names. */
export type CodeLanguageMetadata = {
  id: string;
  name: string;
  chrome: "terminal" | "file";
  aliases?: readonly string[];
  extensions?: readonly string[];
};

/** Every language the app shows, one row each; a new language is a new row. */
export const CODE_LANGUAGE_METADATA: readonly CodeLanguageMetadata[] = [
  { id: "text", name: "Text", chrome: "file" },
  { id: "bash", name: "Bash", chrome: "terminal", aliases: ["sh", "shell", "zsh"], extensions: ["sh", "bash"] },
  { id: "console", name: "Terminal", chrome: "terminal" },
  { id: "python", name: "Python", chrome: "file", aliases: ["py"], extensions: ["py"] },
  { id: "javascript", name: "JavaScript", chrome: "file", aliases: ["js", "jsx"], extensions: ["js", "jsx"] },
  { id: "typescript", name: "TypeScript", chrome: "file", aliases: ["ts", "tsx"], extensions: ["ts", "tsx"] },
  { id: "json", name: "JSON", chrome: "file", extensions: ["json"] },
  { id: "yaml", name: "YAML", chrome: "file", aliases: ["yml"], extensions: ["yaml", "yml"] },
  { id: "rust", name: "Rust", chrome: "file", aliases: ["rs"], extensions: ["rs"] },
  { id: "toml", name: "TOML", chrome: "file", extensions: ["toml"] },
  { id: "ini", name: "INI", chrome: "file", extensions: ["ini"] },
  { id: "markdown", name: "Markdown", chrome: "file", aliases: ["md"] },
  { id: "dockerfile", name: "Dockerfile", chrome: "file", aliases: ["docker"] },
  { id: "mermaid", name: "Mermaid diagram", chrome: "file" },
];

/** Find a language by its stored ID or one of its aliases. */
export function codeLanguageMetadata(value: unknown): CodeLanguageMetadata | undefined {
  return CODE_LANGUAGE_METADATA.find(/** Match the ID or an alias. */ (language) => language.id === value || language.aliases?.includes(String(value)));
}
