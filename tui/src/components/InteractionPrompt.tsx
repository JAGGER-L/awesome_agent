import type { PendingInteraction } from "../interaction/model.js";
import { useMemo } from "react";
import { approvalPages, escapeAction } from "../interaction/approval-review.js";
import { SelectionPanel } from "./interactions/index.js";

export function InteractionPrompt({
  interaction,
  selected,
  width = 80,
  reviewPage = 0,
  exitSelection,
  submitting = false,
  message,
}: {
  readonly interaction: PendingInteraction;
  readonly selected: number;
  readonly width?: number;
  readonly reviewPage?: number;
  readonly exitSelection?: 0 | 1 | undefined;
  readonly submitting?: boolean;
  readonly message?: string;
}) {
  const pages = useMemo(
    () => approvalPages(interaction, width),
    [interaction, width],
  );
  if (exitSelection !== undefined) {
    return (
      <SelectionPanel
        width={width}
        title="Leave this recovery pending?"
        submitting={submitting}
        selected={exitSelection}
        message={message}
        escapeLabel="back"
        options={[
          {
            value: "back",
            label: "Return to recovery",
            selected: exitSelection === 0,
          },
          {
            value: "exit",
            selected: exitSelection === 1,
            label: "Exit and decide next time",
            description: "Keep the checkpoint and current files.",
          },
        ]}
      />
    );
  }
  const index = Math.min(reviewPage, pages.length - 1);
  const title = pages[index] ?? "";
  return (
    <SelectionPanel
      width={width}
      title={
        pages.length > 1
          ? `${title}\n← → · ${index + 1}/${pages.length} · Home/End`
          : title
      }
      submitting={submitting}
      message={message}
      variant={
        interaction.interaction_kind === "full_access_confirmation"
          ? "warning"
          : interaction.operation === "delete"
            ? "danger"
            : "neutral"
      }
      escapeLabel={escapeAction(interaction) ?? null}
      selected={selected}
      options={interaction.choices.map((choice, index) => ({
        value: choice.decision,
        label: choice.label,
        ...(choice.description === undefined
          ? {}
          : { description: choice.description }),
        selected: index === selected,
      }))}
    />
  );
}
