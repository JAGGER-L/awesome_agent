import { visibleControls } from "../layout/literal.js";
import type { CommandName, CommandPayload } from "../protocol/commands.js";
import type { HelpResult } from "./help.js";

export interface PresentationRow {
  readonly label: string;
  readonly value: string;
  readonly status?: "normal" | "success" | "warning" | "danger";
}

export type CommandPresentation =
  | {
      readonly kind: "panel";
      readonly title: string;
      readonly rows: readonly PresentationRow[];
      readonly tone: "info" | "success" | "warning" | "danger";
    }
  | {
      readonly kind: "notice";
      readonly message: string;
      readonly tone: "info" | "success" | "warning";
    }
  | { readonly kind: "empty"; readonly title: string; readonly message: string }
  | {
      readonly kind: "progress";
      readonly message: string;
      readonly tone: "info" | "success" | "danger";
    }
  | {
      readonly kind: "markdown";
      readonly title: string;
      readonly source: string;
      readonly tone: "info" | "warning";
    }
  | {
      readonly kind: "diff";
      readonly title: "Diff";
      readonly changeSetId?: string;
      readonly source: string;
    }
  | {
      readonly kind: "error";
      readonly title: string;
      readonly message: string;
    }
  | {
      readonly kind: "change";
      readonly title: "Undo" | "Redo";
      readonly changeSetId: string;
      readonly lifecycle: string;
      readonly paths: readonly string[];
      readonly warning?: string;
    };

export function formatTokenCount(value: number): string {
  const absolute = Math.abs(value);
  if (absolute >= 1024 ** 2) return `${formatUnit(value / 1024 ** 2)}M`;
  if (absolute >= 1024) return `${formatUnit(value / 1024)}K`;
  return `${value}`;
}

export function presentHelpResult(result: HelpResult): CommandPresentation {
  return panel(
    "/help",
    result.rows.map((row) => ({
      label: row.usage,
      value: row.description,
    })),
  );
}

export function presentCommandPayload(
  command: CommandName,
  payload: CommandPayload,
): CommandPresentation {
  const title = `/${command}`;
  switch (payload.kind) {
    case "notice":
      return { kind: "notice", message: payload.message, tone: "info" };
    case "thread_transition":
      return {
        kind: "notice",
        message:
          payload.transition.reason === "new"
            ? "New conversation started"
            : payload.transition.reason === "fork"
              ? `Forked · ${payload.transition.thread.view.thread.title}`
              : `Resumed · ${payload.transition.thread.view.thread.title}`,
        tone: "success",
      };
    case "thread_retry":
      return {
        kind: "notice",
        message: `Retry started · ${payload.transition.thread.view.thread.title}`,
        tone: "success",
      };
    case "thread_renamed":
      return {
        kind: "notice",
        message: `Conversation renamed · ${payload.thread.title}`,
        tone: "success",
      };
    case "context":
      return panel(title, [
        ...(["instructions", "conversation", "files", "memory"] as const).map(
          (name) => ({
            label: humanize(name),
            value: formatTokenCount(
              payload.categories.find((category) => category.name === name)
                ?.estimated_tokens ?? 0,
            ),
          }),
        ),
        {
          label: "Snapshot estimate",
          value: formatTokenCount(payload.total_tokens),
        },
        {
          label: "Configured total",
          value: formatTokenCount(payload.budget_tokens),
        },
        { label: "Limits and sources", value: "/context details" },
      ]);
    case "context_details":
      return panel("/context details", [
        {
          label: "Current input limit",
          value:
            payload.current_input_limit?.toString() ??
            "Unavailable · check /doctor",
        },
        {
          label: "Latest snapshot",
          value: payload.snapshot_turn_id ?? "None recorded",
        },
        ...(payload.snapshot_turn_id
          ? [
              {
                label: "Snapshot estimate",
                value: String(payload.snapshot_estimated_tokens),
              },
              {
                label: "Snapshot input limit",
                value: payload.snapshot_input_limit?.toString() ?? "Unknown",
              },
              {
                label: "Summary through",
                value: payload.summary_through
                  ? `#${payload.summary_through}`
                  : "No recorded coverage",
              },
              {
                label: "History entries omitted",
                value: payload.omitted_history_entries?.toString() ?? "Unknown",
              },
              {
                label: "Truncated sources",
                value: String(payload.truncated_sources),
              },
              {
                label: "Explicit paths",
                value: `${payload.files.length} of ${payload.file_count}`,
              },
              ...payload.files.map((item, index) => ({
                label: `Path ${index + 1}`,
                value: `${visibleControls(item.path)} · ~${item.estimated_tokens} tokens${item.truncated ? " · truncated" : ""}`,
              })),
            ]
          : []),
      ]);
    case "compact":
      if (
        payload.usage.model_calls === 0 &&
        payload.new_covered_entry_sequence ===
          payload.old_covered_entry_sequence
      ) {
        return {
          kind: "progress",
          message:
            "Context unchanged · latest 4 completed turns are kept · no new earlier history · 0 model calls",
          tone: "info",
        };
      }
      return {
        kind: "progress",
        message: `Context compressed · through #${payload.new_covered_entry_sequence} · ${payload.usage.model_calls} model call${payload.usage.model_calls === 1 ? "" : "s"}`,
        tone: "success",
      };
    case "model":
      return {
        kind: "notice",
        message: `Model · ${payload.model}`,
        tone: "success",
      };
    case "thinking":
      return {
        kind: "notice",
        message: `Thinking · ${payload.enabled ? "On" : "Off"}`,
        tone: "info",
      };
    case "workspace":
      return { kind: "notice", message: payload.path, tone: "info" };
    case "thread_export":
      return panel(
        title,
        [
          { label: "Thread", value: payload.thread_id },
          { label: "Path", value: payload.path },
          { label: "Format", value: humanize(payload.format) },
          { label: "Status", value: humanize(payload.write_status) },
          { label: "Bytes", value: `${payload.byte_count}` },
          ...(payload.change_set_id
            ? [{ label: "Change set", value: payload.change_set_id }]
            : []),
        ],
        payload.write_status === "unchanged" ? "info" : "success",
      );
    case "diff":
      return payload.content
        ? {
            kind: "diff",
            title: "Diff",
            source: payload.content,
            ...(payload.change_set_id
              ? { changeSetId: payload.change_set_id }
              : {}),
          }
        : {
            kind: "empty",
            title: payload.change_set_id
              ? `${title} · ${payload.change_set_id}`
              : title,
            message: "No recorded file changes in this selection",
          };
    case "change":
      return {
        kind: "change",
        title: payload.action === "undo" ? "Undo" : "Redo",
        changeSetId: payload.change_set_id,
        lifecycle: humanize(payload.lifecycle),
        paths: payload.restored_paths,
        ...(payload.warning ? { warning: payload.warning } : {}),
      };
    case "tools":
      return payload.tools.length === 0 &&
        payload.unavailable_tools.length === 0
        ? { kind: "empty", title, message: "No tools available" }
        : panel(title, [
            ...payload.tools.map((tool) => ({
              label: tool.name,
              value: `${
                tool.approval_required ? "Approval required" : "Available"
              } · ${
                tool.read_only ? "Read-only" : "May have side effects"
              } — ${tool.description}`,
              status: tool.approval_required
                ? ("warning" as const)
                : ("success" as const),
            })),
            ...payload.unavailable_tools.map((tool) => ({
              label: tool.name,
              value: `Unavailable · ${
                tool.read_only ? "Read-only" : "May have side effects"
              } — ${tool.description} · Reason: ${tool.reason} · Hint: ${
                tool.hint
              }`,
              status: "warning" as const,
            })),
          ]);
    case "web_status":
      return panel(title, [
        { label: "Enabled", value: payload.enabled ? "On" : "Off" },
        { label: "Provider", value: "Tavily" },
        {
          label: "Credential",
          value: payload.credential_configured ? "Configured" : "Missing",
          status: payload.credential_configured ? "success" : "warning",
        },
        {
          label: "Available",
          value: payload.available ? "Yes" : "No",
          status: payload.available ? "success" : "warning",
        },
        {
          label: "Thread access",
          value: payload.thread_authorized ? "Authorized" : "Approval required",
        },
        { label: "Requests per Turn", value: `${payload.requests_per_turn}` },
        {
          label: "Proxy",
          value: payload.proxy_configured ? "Configured" : "Off",
        },
        ...(payload.diagnostic_code
          ? [
              {
                label: "Diagnostic",
                value: payload.diagnostic_code,
                status: "warning" as const,
              },
            ]
          : []),
        { label: "Disclosure", value: payload.disclosure },
      ]);
    case "skills":
      return panel(title, [
        { label: "Active", value: payload.active_mode },
        ...payload.skills.map((skill) => ({
          label: skill.name,
          value: skill.description,
        })),
        ...payload.diagnostics.map((diagnostic) => ({
          label: diagnostic.name ?? diagnostic.code,
          value: diagnostic.message,
          status: "warning" as const,
        })),
      ]);
    case "mcp":
      return payload.servers.length === 0
        ? { kind: "empty", title, message: "No MCP servers configured" }
        : panel(
            title,
            payload.servers.map((server) => ({
              label: server.server_id,
              value: server.detail ?? humanize(server.state),
              status: server.state === "error" ? "danger" : "normal",
            })),
          );
    case "memory_status":
      return panel(title, [
        { label: "Local", value: payload.local_enabled ? "On" : "Off" },
        {
          label: "Cloud · Mem0",
          value: payload.cloud_enabled
            ? "On across sessions and workspaces · automatic search with eligible task text and optional fact storage"
            : "Off · does not delete saved cloud data",
        },
      ]);
    case "memory_document":
      return payload.entries.length === 0
        ? { kind: "empty", title, message: "No memories" }
        : panel(
            title,
            payload.entries.map((entry) => ({
              label: entry.id,
              value: entry.content,
            })),
          );
    case "memory_search":
      return payload.memories.length === 0
        ? { kind: "empty", title, message: "No memories found" }
        : panel(
            title,
            payload.memories.map((memory) => ({
              label: memory.scope,
              value: memory.content,
            })),
          );
    case "memory_mutation":
      return panel(title, [
        { label: "Provider", value: humanize(payload.provider) },
        { label: "Status", value: humanize(payload.status) },
      ]);
    case "status": {
      const snapshot = payload.snapshot;
      return panel(title, [
        { label: "Version", value: snapshot.version },
        { label: "Workspace", value: snapshot.workspace_path },
        {
          label: "Thread",
          value: `${snapshot.thread_title} · ${snapshot.thread_display_id}`,
        },
        { label: "Model", value: snapshot.model_identity.effective_model },
        { label: "Credentials", value: statusCredential(snapshot) },
        ...(snapshot.configuration_valid
          ? []
          : [
              {
                label: "Configuration",
                value: "Invalid · check /doctor",
                status: "danger" as const,
              },
            ]),
        { label: "Permissions", value: humanize(snapshot.permission_mode) },
        {
          label: "Context",
          value: `${formatTokenCount(snapshot.context_used_tokens)} / ${formatTokenCount(snapshot.context_budget_tokens)}`,
        },
        {
          label: "Thinking",
          value: snapshot.thinking_enabled ? "On" : "Off",
        },
        { label: "Skill", value: humanize(snapshot.skill_mode) },
        {
          label: "Memory",
          value: `Local ${snapshot.local_memory_enabled ? "On" : "Off"} · Cloud Mem0 ${snapshot.mem0_enabled ? "On" : "Off"}`,
        },
        {
          label: "MCP",
          value: `${snapshot.mcp_ready} ready · ${snapshot.mcp_degraded} degraded`,
        },
        {
          label: "Operation",
          value:
            snapshot.operation_status === "idle"
              ? "Idle"
              : `Active · ${snapshot.operation_id ?? "Unknown"}`,
        },
        {
          label: "Changes",
          value:
            snapshot.changed_file_count === 0
              ? "None"
              : `${snapshot.changed_file_count} ${snapshot.changed_file_count === 1 ? "file" : "files"} modified`,
        },
      ]);
    }
    case "usage": {
      const unknown =
        payload.usage.model_calls > 0 &&
        [
          payload.usage.input_tokens,
          payload.usage.output_tokens,
          payload.usage.reasoning_tokens,
          payload.usage.cache_read_tokens,
          payload.usage.cache_write_tokens,
        ].every((value) => value === 0);
      const usageTokens = (count: number) =>
        unknown ? "Unknown" : formatTokenCount(count);
      return panel(title, [
        {
          label: "Token source",
          value: unknown
            ? "No token counts available"
            : "Provider totals · missing fields may show 0",
        },
        {
          label: "Input tokens",
          value: usageTokens(payload.usage.input_tokens),
        },
        {
          label: "Output tokens",
          value: usageTokens(payload.usage.output_tokens),
        },
        {
          label: "Reasoning tokens",
          value: usageTokens(payload.usage.reasoning_tokens),
        },
        {
          label: "Cache read tokens",
          value: usageTokens(payload.usage.cache_read_tokens),
        },
        {
          label: "Cache write tokens",
          value: usageTokens(payload.usage.cache_write_tokens),
        },
        { label: "Model calls", value: `${payload.usage.model_calls}` },
        { label: "Tool calls", value: `${payload.usage.tool_calls}` },
        {
          label: "Provider retries",
          value: `${payload.usage.provider_retries}`,
        },
        { label: "Compressions", value: `${payload.usage.compressions}` },
        { label: "Web reservations", value: `${payload.usage.web_requests}` },
        {
          label: "Active execution",
          value: formatDuration(payload.usage.active_execution_seconds),
        },
      ]);
    }
    case "doctor":
      return panel(
        title,
        payload.checks.map((check) => ({
          label: check.name,
          value: check.detail
            ? `${doctorStatus(check.status)} · ${check.detail}`
            : doctorStatus(check.status),
          status:
            check.status === "error" || check.status === "invalid"
              ? "danger"
              : "normal",
        })),
      );
    case "config":
      return panel(title, [
        {
          label: "Sources",
          value: payload.sources.join(" → ") || "Defaults",
        },
        {
          label: "DeepSeek",
          value: credentialState(payload.credentials.deepseek),
        },
        { label: "Kimi", value: credentialState(payload.credentials.kimi) },
        { label: "Mem0", value: credentialState(payload.credentials.mem0) },
        { label: "Tavily", value: credentialState(payload.credentials.tavily) },
      ]);
    case "permissions":
      return {
        kind: "notice",
        message: `Permissions · ${humanize(payload.mode)}`,
        tone: "info",
      };
    default:
      return assertNever(payload);
  }
}

export function presentCommandError(
  command: CommandName,
  _code: string,
  message: string,
): CommandPresentation {
  return { kind: "error", title: `/${command}`, message };
}

function panel(
  title: string,
  rows: readonly PresentationRow[],
  tone: "info" | "success" | "warning" | "danger" = "info",
): CommandPresentation {
  return { kind: "panel", title, rows, tone };
}

function statusCredential(
  snapshot: Extract<CommandPayload, { kind: "status" }>["snapshot"],
): string {
  if (!snapshot.credential_source) return "Not configured";
  const source =
    snapshot.credential_source === "environment" ? "Environment" : "Awesome";
  return snapshot.credential_source_available
    ? source
    : `${source} · Unavailable`;
}

function credentialState(credential: {
  readonly selected_source?: "environment" | "awesome" | null | undefined;
  readonly environment_configured: boolean;
  readonly awesome_configured: boolean;
}): string {
  if (credential.selected_source === "environment") {
    return credential.environment_configured
      ? "Environment"
      : "Environment · Unavailable";
  }
  if (credential.selected_source === "awesome") {
    return credential.awesome_configured ? "Awesome" : "Awesome · Unavailable";
  }
  return "Not configured";
}

function doctorStatus(status: string): string {
  return status === "ok" ? "OK" : humanize(status);
}

function humanize(value: string): string {
  const words = value.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function formatUnit(value: number): string {
  return Number.isInteger(value) ? `${value}` : value.toFixed(1);
}

function formatDuration(seconds: number): string {
  if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
  if (seconds < 60) return `${formatUnit(seconds)}s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}m ${Math.round(seconds - minutes * 60)}s`;
}

function assertNever(value: never): never {
  throw new Error(`Unhandled command payload kind: ${String(value)}`);
}
