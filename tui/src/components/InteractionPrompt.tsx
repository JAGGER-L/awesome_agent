import type { PendingInteraction } from "../interaction/model.js";
import { useMemo } from "react";
import { approvalPages } from "../interaction/approval-review.js";
import { SelectionPanel } from "./interactions/index.js";

export function InteractionPrompt({
  interaction,
  selected,
  width = 80,
  reviewPage = 0,
  submitting = false,
  message,
}: {
  readonly interaction: PendingInteraction;
  readonly selected: number;
  readonly width?: number;
  readonly reviewPage?: number;
  readonly submitting?: boolean;
  readonly message?: string;
}) {
  const pages = useMemo(
    () => approvalPages(interaction, width),
    [interaction, width],
  );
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
