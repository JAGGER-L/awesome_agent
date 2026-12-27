import { visibleControls } from "../layout/literal.js";
import { wrapLiteral } from "../layout/wrap-literal.js";
import type { MethodValue } from "../protocol/methods.js";
import { hydrateThreadPage } from "./hydrate.js";
import type { TranscriptBlock } from "./model.js";

type ThreadPage = MethodValue["thread.read"];

export function isEarlierPage(
  page: ThreadPage,
  threadId: string,
  workspaceKey: string,
  before: number,
): boolean {
  const { thread, entries } = page.view;
  if (
    thread.id !== threadId ||
    thread.workspace_key !== workspaceKey ||
    !entries.length
  )
    return false;
  const ids = new Set<string>();
  let previous = 0;
  for (const entry of entries) {
    if (
      entry.thread_id !== threadId ||
      entry.sequence >= before ||
      entry.sequence <= previous ||
      ids.has(entry.id)
    )
      return false;
    previous = entry.sequence;
    ids.add(entry.id);
  }
  return !page.has_more || page.next_before_sequence === entries[0]?.sequence;
}

function lines(block: TranscriptBlock): string[] {
  switch (block.kind) {
    case "user":
      return [`You · ${block.text}`];
    case "assistant":
      return [`Awesome · ${block.text}`];
    case "direct_command":
      return [`! ${block.command}`];
    case "tools":
      return block.items.map((item) =>
        [item.name, item.outcome, item.summary].filter(Boolean).join(" · "),
      );
    case "change":
      return [
        `Changes · ${block.change_set_id} · ${block.lifecycle} · ${block.changes.length} files`,
      ];
    case "warning":
    case "error":
      return [`${block.code} · ${block.message}`];
    default:
      return [];
  }
}

// Keep only this page in memory. Hydration assigns tool/change evidence to
// one anchor entry even when a Turn straddles the exclusive cursor.
export function historyRows(page: ThreadPage, columns: number): string[] {
  return hydrateThreadPage(page)
    .blocks.flatMap(lines)
    .flatMap((text) => text.split("\n"))
    .flatMap((line) => wrapLiteral(visibleControls(line), columns));
}
