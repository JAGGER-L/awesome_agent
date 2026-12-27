import {
  commandNames,
  commandOwners,
  type CommandName,
  type CommandOwner,
} from "../protocol/commands.js";

export interface CommandMetadata {
  readonly name: CommandName;
  readonly owner: CommandOwner;
  readonly completion: `/${CommandName}`;
  readonly usage: string;
  readonly description: string;
  readonly examples: readonly string[];
}

const metadata: Readonly<
  Record<CommandName, Omit<CommandMetadata, "name" | "owner">>
> = {
  new: entry("new", "/new", "Start a new thread"),
  rename: entry("rename", "/rename <title>", "Rename the current conversation"),
  resume: entry("resume", "/resume [thread_id]", "Resume a previous thread"),
  fork: entry(
    "fork",
    "/fork [turn_id]",
    "Fork this conversation from a terminal Turn",
  ),
  retry: entry(
    "retry",
    "/retry [turn_id]",
    "Fork a terminal Turn and run it again with its frozen settings",
  ),
  search: entry(
    "search",
    "/search <query> [thread_id]",
    "Search conversations in this workspace; quote multi-word queries",
    ['/search "provider retry"', '/search "provider retry" thread_123'],
  ),
  context: entry(
    "context",
    "/context [details]",
    "Inspect the latest estimates, input limits and files",
  ),
  compact: entry(
    "compact",
    "/compact",
    "Summarize older history and keep the latest 4 completed turns",
  ),
  model: entry("model", "/model [provider]", "Choose a Provider and model"),
  auth: entry(
    "auth",
    "/auth [provider]",
    "Manage keys for DeepSeek, Kimi, Mem0 and Tavily",
  ),
  thinking: entry(
    "thinking",
    "/thinking [on|off]",
    "Show or choose thinking mode",
  ),
  workspace: entry(
    "workspace",
    "/workspace",
    "Show the current workspace path",
  ),
  diff: entry(
    "diff",
    "/diff [change_set_id]",
    "Review the latest workspace ChangeSet or an exact ID",
  ),
  export: entry(
    "export",
    "/export <workspace-relative-path> [markdown|json]",
    "Export the current conversation",
    ["/export reports/thread.md", "/export reports/thread.json json"],
  ),
  undo: entry(
    "undo",
    "/undo [change_set_id]",
    "Undo the latest workspace ChangeSet or an exact ID if applied and reversible",
  ),
  redo: entry(
    "redo",
    "/redo [change_set_id]",
    "Redo the latest workspace ChangeSet or an exact ID if undone",
  ),
  tools: entry("tools", "/tools", "List available tools"),
  web: entry(
    "web",
    "/web [on|off|status|revoke]",
    "Show or configure Tavily Web access",
  ),
  skills: entry(
    "skills",
    "/skills [auto|off|name]",
    "Show or choose the active skill",
  ),
  mcp: entry("mcp", "/mcp", "Show MCP server status"),
  memory: entry("memory", "/memory", "Show or configure memory"),
  status: entry("status", "/status", "Show current agent status"),
  usage: entry("usage", "/usage", "Show token and operation usage"),
  doctor: entry(
    "doctor",
    "/doctor",
    "Run diagnostics and check configured DeepSeek and Kimi credentials online",
  ),
  config: entry("config", "/config", "Show effective configuration"),
  permissions: entry(
    "permissions",
    "/permissions",
    "Show or choose permission mode",
  ),
  help: entry("help", "/help [command]", "Show command help"),
  theme: entry(
    "theme",
    "/theme [system|dark|light]",
    "Show or choose the color theme",
  ),
  copy: entry(
    "copy",
    "/copy",
    "Copy the latest assistant answer to the clipboard",
  ),
  quit: entry("quit", "/quit", "Quit Awesome"),
};

function entry<Name extends CommandName>(
  name: Name,
  usage: string,
  description: string,
  examples: readonly string[] = [usage],
): Omit<CommandMetadata, "name" | "owner"> {
  return {
    completion: `/${name}`,
    usage,
    description,
    examples,
  };
}

export const COMMAND_CATALOG: readonly CommandMetadata[] = commandNames.map(
  (name) => ({
    name,
    owner: commandOwners[name],
    ...metadata[name],
  }),
);

export function findCommand(name: string): CommandMetadata | undefined {
  return COMMAND_CATALOG.find((command) => command.name === name);
}
