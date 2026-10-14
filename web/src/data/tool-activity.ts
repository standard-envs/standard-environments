/** Shell tools by recorded tool name, with the argument that holds the command line. */
export const SHELL_TOOLS: Readonly<Record<string, string>> = {
  Bash: "command", bash: "command", bash_command: "command", shell: "command",
  exec_command: "cmd", run_shell_command: "command",
};

/** Code-mode wrappers whose argument is a script calling `tools.<name>({...})`, such as Codex `exec`. */
export const CODE_MODE_TOOLS: Readonly<Record<string, string>> = { exec: "input" };

/** Words that only launch another command: the options that take a separate value, and the positional words before the command. */
export const WRAPPERS: Readonly<Record<string, { valued: readonly string[]; positional: number }>> = {
  sudo: { valued: ["-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T"], positional: 0 },
  timeout: { valued: ["-k", "-s", "--kill-after", "--signal"], positional: 1 },
  env: { valued: ["-u", "-C", "-S", "--unset", "--chdir", "--split-string"], positional: 0 },
  nice: { valued: ["-n", "--adjustment"], positional: 0 },
  exec: { valued: ["-a"], positional: 0 },
  time: { valued: ["-f", "-o", "--format", "--output"], positional: 0 },
  nohup: { valued: [], positional: 0 }, command: { valued: [], positional: 0 },
};
/** Shell built-ins that set context for the next command rather than doing work. */
const CONTEXT = new Set(["cd", "export", "set", "source", "."]);
/** Control words that open or close a clause holding no command; that clause is skipped. */
const CLAUSES = new Set(["for", "case", "select", "done", "fi", "esac", "}"]);
/** Control words placed before a command; the command after them is the program. */
const KEYWORDS = new Set(["do", "then", "else", "elif", "if", "while", "until", "!", "{"]);

interface RecordedCall { function_name?: unknown; arguments?: unknown }

/** Read a JS string literal, or an array of string literals, at `start`; no recursion, so nesting cannot exhaust the stack. */
function literal(source: string, start: number): { value: string | string[]; end: number } | null {
  if (source[start] !== "[") return stringLiteral(source, start);
  const items: string[] = [];
  let i = start + 1;
  while (i < source.length) {
    while (/[\s,]/.test(source[i] ?? "")) i++;
    if (source[i] === "]") return { value: items, end: i + 1 };
    const item = stringLiteral(source, i);
    if (!item) return null;
    items.push(item.value);
    i = item.end;
  }
  return null;
}

/** Read one quoted JS string at `start`, returning its unescaped value and the index after it. */
function stringLiteral(source: string, start: number): { value: string; end: number } | null {
  const open = source[start];
  if (open !== "\"" && open !== "'" && open !== "`") return null;
  let text = "";
  for (let i = start + 1; i < source.length; i++) {
    const c = source[i];
    if (c === "\\") { const next = source[++i]; text += next === "n" ? "\n" : next === "t" ? "\t" : next ?? ""; continue; }
    if (c === open) return { value: text, end: i + 1 };
    text += c;
  }
  return null;
}

/** `tools.<name>(` calls in a code-mode script, skipping text inside string literals. */
function innerCalls(script: string): { name: string; index: number }[] {
  const calls: { name: string; index: number }[] = [];
  const call = /tools\.([A-Za-z_]\w*)\s*\(/y;
  for (let i = 0; i < script.length;) {
    if (script[i] === "\"" || script[i] === "'" || script[i] === "`") { const quoted = stringLiteral(script, i); if (!quoted) break; i = quoted.end; continue; }
    call.lastIndex = i;
    const match = !/\w/.test(script[i - 1] ?? "") ? call.exec(script) : null;
    if (match) { calls.push({ name: match[1], index: i }); i += match[0].length; } else i++;
  }
  return calls;
}

/** Turn an argv array into the command line a shell would run. */
function commandLine(value: unknown): string | null {
  if (typeof value === "string") return value;
  if (!Array.isArray(value) || !value.every((v) => typeof v === "string")) return null;
  if (value.length >= 3 && /^(?:ba|z)?sh$/.test(value[0].split("/").pop()!) && /^-\w*c$/.test(value[1])) return value[2];
  return value.join(" ");
}

/** The program a command line runs, skipping context-only steps such as `cd`. */
export function shellProgram(line: string): string | null {
  const programs = line.split(/&&|\|\||[;|\n]/).flatMap((segment) => {
    const words = segment.trim().split(/\s+/).filter(Boolean);
    if (CLAUSES.has(words[0])) return [];
    let i = 0;
    while (i < words.length) {
      if (/^\w+=/.test(words[i]) || KEYWORDS.has(words[i])) { i++; continue; }
      const wrapper = Object.hasOwn(WRAPPERS, words[i]) ? WRAPPERS[words[i]] : undefined;
      if (!wrapper) break;
      for (i++; words[i]?.startsWith("-"); i++) if (wrapper.valued.includes(words[i])) i++;
      i += wrapper.positional;
    }
    const word = words[i]?.replace(/^["'(]+|["')]+$/g, "");
    return word ? [word.split("/").pop()!] : [];
  });
  return programs.find((p) => !CONTEXT.has(p)) ?? programs[0] ?? null;
}

/** `table`'s own entry for a recorded name, never an inherited one such as `toString`. */
function own(table: Readonly<Record<string, string>>, name: string): string | undefined {
  return Object.hasOwn(table, name) ? table[name] : undefined;
}

/** Count recorded tools and shell programs; code-mode wrappers count the tools they call. */
export function toolUsage(calls: readonly RecordedCall[]): { tools: Record<string, number>; commands: Record<string, number> } {
  // No prototype, so a tool or program named `__proto__` or `toString` is counted like any other.
  const tools: Record<string, number> = Object.create(null);
  const commands: Record<string, number> = Object.create(null);
  /** Record one tool call and, for a shell tool, its program. */
  const count = (name: string, line: string | null) => {
    tools[name] = (tools[name] ?? 0) + 1;
    const program = line == null ? null : shellProgram(line);
    if (program) commands[program] = (commands[program] ?? 0) + 1;
  };
  for (const call of calls) {
    const name = typeof call.function_name === "string" ? call.function_name : "unknown";
    const args = call.arguments !== null && typeof call.arguments === "object" ? call.arguments as Record<string, unknown> : {};
    const wrapper = own(CODE_MODE_TOOLS, name);
    const script = wrapper ? args[wrapper] : undefined;
    const inner = typeof script === "string" ? innerCalls(script) : [];
    const shell = own(SHELL_TOOLS, name);
    if (!inner.length) { count(name, shell ? commandLine(args[shell]) : null); continue; }
    inner.forEach((found, index) => {
      const tool = found.name;
      const body = (script as string).slice(found.index, inner[index + 1]?.index ?? undefined);
      const key = own(SHELL_TOOLS, tool);
      const at = key ? new RegExp(`["']?\\b${key}["']?\\s*:\\s*`).exec(body) : null;
      count(tool, at ? commandLine(literal(body, at.index + at[0].length)?.value) : null);
    });
  }
  return { tools, commands };
}
