import type { MethodValue } from "../protocol/index.js";
import type { ChangeSummaryBlock, ToolItem, TranscriptBlock } from "./model.js";

type ThreadPage = MethodValue["thread.read"];
type Turn = ThreadPage["view"]["turns"][number];
type Tool = ThreadPage["view"]["tool_activities"][number];

export function isAnswerTermination(reason: string | undefined): boolean {
  return [
    "completed",
    "stop",
    "budget_final_response",
    "tool_budget_exhausted",
    "active_time_budget_exhausted",
  ].includes(reason ?? "");
}

export function terminalNotice(
  turn: Turn,
  partial = false,
): TranscriptBlock | undefined {
  const owner = `turn:${turn.id}`;
  if (turn.status === "failed" || turn.status === "cancelled") {
    return {
      key: `${owner}:error`,
      owner,
      kind: "error",
      code: turn.error_code ?? turn.status,
      message: partial
        ? `Partial output · ${turn.termination_reason ?? turn.error_code ?? turn.status}`
        : (turn.termination_reason ?? `Turn ${turn.status}`),
    };
  }
  if (
    turn.status === "completed" &&
    turn.termination_reason !== undefined &&
    !isAnswerTermination(turn.termination_reason)
  ) {
    return {
      key: `${owner}:warning`,
      owner,
      kind: "warning",
      code: "inconsistent_completion",
      count: 1,
      message: `Recorded answer may be incomplete · ${turn.termination_reason}`,
    };
  }
  return undefined;
}

function ownerOf(record: {
  readonly turn_id?: string | undefined;
  readonly operation_id?: string | undefined;
}): string | undefined {
  if (record.turn_id) return `turn:${record.turn_id}`;
  return record.operation_id ? `operation:${record.operation_id}` : undefined;
}

interface Evidence {
  readonly tools: Map<string, Tool>;
  readonly changes: ChangeSummaryBlock[];
}

// Each Turn owns its evidence even when one of its Operations is also recorded.
// Only Direct entries use an Operation without a Turn as the anchor.
export function indexEvidence(page: ThreadPage): Map<string, Evidence> {
  const index = new Map<string, Evidence>();
  function evidence(owner: string): Evidence {
    let group = index.get(owner);
    if (!group) {
      group = { tools: new Map(), changes: [] };
      index.set(owner, group);
    }
    return group;
  }
  for (const tool of [...page.view.tool_activities].sort(
    (a, b) => a.sequence - b.sequence,
  )) {
    const owner = ownerOf(tool);
    if (owner) evidence(owner).tools.set(tool.call_id, tool);
  }
  const seen = new Set<string>();
  for (const change of page.change_sets) {
    const owner = ownerOf(change);
    const auditMissing = Boolean(change.turn_id && !change.operation_id);
    if (
      !owner ||
      (!auditMissing && change.changes.length === 0) ||
      seen.has(change.change_set_id)
    )
      continue;
    seen.add(change.change_set_id);
    evidence(owner).changes.push({
      key: `change:${change.change_set_id}`,
      owner,
      kind: "change",
      change_set_id: change.change_set_id,
      lifecycle: change.lifecycle,
      ...(auditMissing ? { audit_missing: true } : {}),
      changes: change.changes,
    });
  }
  return index;
}

export function durableToolItem(
  tool: MethodValue["thread.read"]["view"]["tool_activities"][number],
): ToolItem {
  return {
    call_id: tool.call_id,
    name: tool.tool_name,
    verb: toolVerb(tool.tool_name),
    outcome: tool.outcome,
    started_at: tool.created_at,
    summary: tool.result_summary,
    duration_ms: tool.duration_ms,
    ...(tool.error_code === undefined ? {} : { error_code: tool.error_code }),
  };
}

function toolVerb(name: string): string {
  const known: Record<string, string> = {
    delete: "Delete",
    edit_file: "Edit",
    execute: "Run",
    glob: "Glob",
    grep: "Grep",
    ls: "List",
    read_file: "Read",
    write_file: "Write",
  };
  return known[name] ?? name;
}
