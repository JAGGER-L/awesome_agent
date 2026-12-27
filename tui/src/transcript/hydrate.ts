import type { MethodValue } from "../protocol/index.js";
import type { TranscriptBlock, TranscriptProjection } from "./model.js";

import { indexEvidence, durableToolItem, terminalNotice } from "./durable.js";

type ThreadPage = MethodValue["thread.read"];

export function reconcileDirectOperation(
  operationId: string,
  page: ThreadPage,
): readonly TranscriptBlock[] {
  const owner = `operation:${operationId}`;
  const blocks = hydrateThreadPage(page).blocks.filter(
    (block) => block.owner === owner,
  );
  if (
    !blocks.some((block) => block.kind === "direct_command") ||
    !blocks.some((block) => block.kind === "tools")
  ) {
    blocks.push({
      owner,
      key: `reconcile:error:${owner}`,
      kind: "error",
      code: "transcript_not_reconciled",
      message:
        "Direct command or tool activity is missing from durable Thread state. Check the workspace before retrying.",
    });
  }
  return blocks;
}

export function hydrateThreadPage(page: ThreadPage): TranscriptProjection {
  const blocks: TranscriptBlock[] = [];
  if (page.has_more) {
    const before = page.next_before_sequence;
    const through = page.view.summary?.covered_entry_sequence;
    blocks.push({
      key: "history:omitted",
      kind: "omitted_history",
      ...(before ? { before_sequence: before } : {}),
      message: [
        "Earlier entries folded",
        ...(through ? [`saved summary through #${through}`] : []),
        ...(before ? ["PgUp or Ctrl+B to read"] : []),
      ].join(" · "),
    });
  }

  const turnsByAnchor = new Map(
    page.view.turns.map((turn) => [
      turn.assistant_entry_id ?? turn.user_entry_id,
      turn,
    ]),
  );
  const evidence = indexEvidence(page);
  function append(owner: string, turn?: ThreadPage["view"]["turns"][number]) {
    const group = evidence.get(owner);
    if (group?.tools.size) {
      blocks.push({
        key: `${owner}:tools`,
        owner,
        kind: "tools",
        items: [...group.tools.values()].map(durableToolItem),
      });
    }
    if (turn) {
      const notice = terminalNotice(turn);
      if (notice) blocks.push(notice);
    }
    if (group) blocks.push(...group.changes);
  }
  for (const entry of [...page.view.entries].sort(
    (a, b) => a.sequence - b.sequence,
  )) {
    const turn = turnsByAnchor.get(entry.id);
    if (entry.kind === "user_message") {
      if (!entry.client_message_id)
        throw new Error("Durable user message has no client identity.");
      blocks.push({
        key: `user:${entry.client_message_id}`,
        kind: "user",
        client_message_id: entry.client_message_id,
        status: "persisted",
        text: entry.content,
      });
      if (turn) append(`turn:${turn.id}`, turn);
    } else if (entry.kind === "assistant_message") {
      if (turn) append(`turn:${turn.id}`, turn);
      blocks.push({
        key: `entry:${entry.id}`,
        kind: "assistant",
        text: entry.content,
        citations: entry.metadata.citations,
        ...(turn ? { owner: `turn:${turn.id}` } : {}),
      });
    } else {
      const operation = entry.metadata.operation_id;
      const owner =
        typeof operation === "string" ? `operation:${operation}` : undefined;
      blocks.push({
        key: `entry:${entry.id}`,
        kind: "direct_command",
        command: entry.content,
        ...(owner ? { owner } : {}),
      });
      if (owner) append(owner);
    }
  }
  return { blocks, thread_id: page.view.thread.id, persisted: true };
}
