/**
 * A narrow reader for the two things a browsing user wants out of `task.toml`:
 * the environment the task runs in, and the MCP servers it declares.
 *
 * Deliberately not a TOML parser. It reads exactly the `[environment]` table
 * and the `[[environment.mcp_servers]]` array of tables, on the subset of TOML
 * those two use — bare keys, basic strings, integers, floats, and single-line
 * string arrays. Anything it does not understand it skips, because this is a
 * reading aid rendered *beside* the raw source, never a substitute for it. A
 * general parser would be a dependency and a correctness liability for a panel
 * whose worst failure mode is showing one field fewer.
 *
 * Table names are matched exactly, so `[verifier.environment]` — a real table
 * in every APEX bundle, with the same key names — is never mistaken for
 * `[environment]`.
 */

export interface McpServerDeclaration {
  readonly name: string;
  readonly transport?: string;
  readonly command?: string;
  readonly args: readonly string[];
}

export interface TaskEnvironment {
  readonly dockerImage?: string;
  readonly networkMode?: string;
  readonly os?: string;
  readonly cpus?: number;
  readonly memoryMb?: number;
  readonly storageMb?: number;
}

export interface TaskTomlFacts {
  readonly environment: TaskEnvironment;
  readonly mcpServers: readonly McpServerDeclaration[];
}

const ENVIRONMENT_TABLE = "environment";
const MCP_SERVERS_TABLE = "environment.mcp_servers";

/** Read a simple metadata grading declaration; unsupported TOML stays unknown. */
export function readTaskGradingType(source: string): string | null {
  if (source.includes('"""') || source.includes("'''")) return null;
  let metadata = false;
  let gradingType: string | null = null;
  let seen = false;
  for (const raw of source.split("\n")) {
    const line = withoutComment(raw).trim();
    if (line.startsWith("[")) {
      metadata = line === "[metadata]";
      continue;
    }
    if (!metadata) continue;
    const pair = keyValue(line);
    if (pair?.[0] !== "grading_type") continue;
    if (seen) return null;
    seen = true;
    const value = asString(pair[1]) ?? /^'([^']*)'$/.exec(pair[1])?.[1];
    gradingType = value && /^[a-z][a-z0-9_]*$/.test(value) ? value : null;
  }
  return gradingType;
}

/** Drop a trailing `#` comment without cutting one that lives inside a string. */
function withoutComment(line: string): string {
  let quoted = false;
  for (let index = 0; index < line.length; index += 1) {
    const char = line[index];
    if (char === '"') quoted = !quoted;
    else if (char === "#" && !quoted) return line.slice(0, index);
  }
  return line;
}

function tableHeader(line: string): string | undefined {
  const match = /^\[\[?([A-Za-z0-9_.-]+)\]?\]$/.exec(line);
  return match?.[1];
}

function keyValue(line: string): readonly [string, string] | undefined {
  const separator = line.indexOf("=");
  if (separator < 1) return undefined;
  const key = line.slice(0, separator).trim();
  if (!/^[A-Za-z0-9_-]+$/.test(key)) return undefined;
  return [key, line.slice(separator + 1).trim()];
}

function asString(raw: string): string | undefined {
  const match = /^"([^"]*)"$/.exec(raw);
  return match?.[1];
}

function asNumber(raw: string): number | undefined {
  if (!/^-?\d+(\.\d+)?$/.test(raw)) return undefined;
  return Number(raw);
}

/** `["clock", "notes"]` on one line. Multi-line arrays resolve to `[]`. */
function asStringArray(raw: string): readonly string[] | undefined {
  if (!raw.startsWith("[")) return undefined;
  if (!raw.endsWith("]")) return [];
  const body = raw.slice(1, -1).trim();
  if (body === "") return [];
  const items = body.split(",").map((item) => asString(item.trim()));
  return items.every((item) => item !== undefined) ? (items as string[]) : [];
}

interface MutableServer {
  name?: string;
  transport?: string;
  command?: string;
  args: string[];
}

export function readTaskToml(source: string): TaskTomlFacts {
  const environment: {
    dockerImage?: string;
    networkMode?: string;
    os?: string;
    cpus?: number;
    memoryMb?: number;
    storageMb?: number;
  } = {};
  const servers: MutableServer[] = [];
  let table = "";

  for (const raw of source.split("\n")) {
    const line = withoutComment(raw).trim();
    if (line === "") continue;

    const header = tableHeader(line);
    if (header !== undefined) {
      table = header;
      if (line.startsWith("[[") && header === MCP_SERVERS_TABLE) {
        servers.push({ args: [] });
      }
      continue;
    }

    const pair = keyValue(line);
    if (pair === undefined) continue;
    const [key, value] = pair;

    if (table === ENVIRONMENT_TABLE) {
      if (key === "docker_image") environment.dockerImage = asString(value);
      else if (key === "network_mode") environment.networkMode = asString(value);
      else if (key === "os") environment.os = asString(value);
      else if (key === "cpus") environment.cpus = asNumber(value);
      else if (key === "memory_mb") environment.memoryMb = asNumber(value);
      else if (key === "storage_mb") environment.storageMb = asNumber(value);
      continue;
    }

    if (table === MCP_SERVERS_TABLE) {
      const server = servers.at(-1);
      if (!server) continue;
      if (key === "name") server.name = asString(value);
      else if (key === "transport") server.transport = asString(value);
      else if (key === "command") server.command = asString(value);
      else if (key === "args") server.args = [...(asStringArray(value) ?? [])];
    }
  }

  return {
    environment: {
      ...(environment.dockerImage ? { dockerImage: environment.dockerImage } : {}),
      ...(environment.networkMode ? { networkMode: environment.networkMode } : {}),
      ...(environment.os ? { os: environment.os } : {}),
      ...(environment.cpus !== undefined ? { cpus: environment.cpus } : {}),
      ...(environment.memoryMb !== undefined
        ? { memoryMb: environment.memoryMb }
        : {}),
      ...(environment.storageMb !== undefined
        ? { storageMb: environment.storageMb }
        : {}),
    },
    // A server with no `name` is not addressable and is dropped rather than
    // rendered as a blank row.
    mcpServers: servers.flatMap((server) =>
      server.name
        ? [
            {
              name: server.name,
              ...(server.transport ? { transport: server.transport } : {}),
              ...(server.command ? { command: server.command } : {}),
              args: server.args,
            },
          ]
        : [],
    ),
  };
}
