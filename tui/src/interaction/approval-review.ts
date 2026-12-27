import { visibleControls } from "../layout/literal.js";
import { wrapLiteral } from "../layout/wrap-literal.js";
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
  if (interaction.capability === "memory.write") {
    // The local before/after target is already JSON. Keep controls visible
    // without wrapping the whole object in a second layer of quotes.
    fields.push(visibleControls(interaction.target));
  } else if (shell || !interaction.prompt.includes(interaction.target)) {
    fields.push(visibleControls(JSON.stringify(interaction.target)));
  }
  const columns = Math.max(2, width - 6);
  const rows = fields.flatMap((field) => wrapLiteral(field, columns));
  const pages: string[] = [];
  for (let index = 0; index < rows.length; index += 5) {
    pages.push(rows.slice(index, index + 5).join("\n"));
  }
  return pages;
}
