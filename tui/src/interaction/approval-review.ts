import { visibleControls } from "../layout/literal.js";
import { graphemes } from "../composer/graphemes.js";
import { displayWidth } from "../composer/viewport.js";
import type { PendingInteraction } from "./model.js";

export function escapeAction(
  interaction: PendingInteraction,
): "exit options" | "deny" | undefined {
  if (interaction.interaction_kind === "recovery_decision")
    return "exit options";
  return interaction.choices.some((choice) => choice.decision === "deny")
    ? "deny"
    : undefined;
}

// The approval target is ephemeral. Do not copy it into transcript state.
export function approvalPages(
  interaction: PendingInteraction,
  width: number,
): readonly string[] {
  const prompt = visibleControls(interaction.prompt);
  if (
    interaction.interaction_kind !== "tool_approval" &&
    interaction.interaction_kind !== "recovery_decision"
  )
    return [prompt];
  const shell = interaction.capability === "shell.execute";
  const fields = [prompt];
  if (shell || !interaction.prompt.includes(interaction.target)) {
    fields.push(visibleControls(JSON.stringify(interaction.target)));
  }
  const columns = Math.max(2, width - 6);
  const rows: string[] = [];
  for (const field of fields) {
    let line = "";
    let used = 0;
    for (const part of graphemes(field)) {
      const size = displayWidth(part);
      if (used + size > columns && line) {
        rows.push(line);
        line = "";
        used = 0;
      }
      line += part;
      used += size;
    }
    rows.push(line);
  }
  const pages: string[] = [];
  for (let index = 0; index < rows.length; index += 5) {
    pages.push(rows.slice(index, index + 5).join("\n"));
  }
  return pages;
}
