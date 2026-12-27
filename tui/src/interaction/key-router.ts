import { mapComposerKey } from "../composer/keymap.js";
import type { ComposerAction } from "../composer/model.js";
import { approvalPages, escapeAction } from "./approval-review.js";
import type { TerminalUiState } from "./model.js";

export interface TerminalKey {
  readonly return: boolean;
  readonly escape: boolean;
  readonly tab: boolean;
  readonly ctrl: boolean;
  readonly meta: boolean;
  readonly shift: boolean;
  readonly backspace: boolean;
  readonly delete: boolean;
  readonly leftArrow: boolean;
  readonly rightArrow: boolean;
  readonly home: boolean;
  readonly end: boolean;
  readonly pageUp: boolean;
  readonly pageDown: boolean;
  readonly upArrow: boolean;
  readonly downArrow: boolean;
}

export type TerminalIntent =
  | { readonly type: "mode.cancel" }
  | { readonly type: "selection.move"; readonly delta: -1 | 1 }
  | { readonly type: "selection.set"; readonly selected: number }
  | { readonly type: "selection.confirm" }
  | { readonly type: "approval.review"; readonly page: number }
  | { readonly type: "recovery.options"; readonly selected: 0 | 1 | undefined }
  | { readonly type: "recovery.exit" }
  | { readonly type: "approval.deny" }
  | { readonly type: "trust.deny" }
  | { readonly type: "state_reset.deny" }
  | { readonly type: "command.complete" }
  | { readonly type: "secret.insert"; readonly text: string }
  | { readonly type: "secret.backspace" }
  | { readonly type: "secret.submit" }
  | { readonly type: "composer.edit"; readonly action: ComposerAction }
  | { readonly type: "composer.submit" }
  | { readonly type: "history.open" }
  | { readonly type: "queue.recall" }
  | { readonly type: "details.toggle" }
  | { readonly type: "lifecycle.evaluate"; readonly input: string };

export function emptyTerminalKey(): TerminalKey {
  return {
    return: false,
    escape: false,
    tab: false,
    ctrl: false,
    meta: false,
    shift: false,
    backspace: false,
    delete: false,
    leftArrow: false,
    rightArrow: false,
    home: false,
    end: false,
    pageUp: false,
    pageDown: false,
    upArrow: false,
    downArrow: false,
  };
}

export function normalizeTerminalKey(
  key: Readonly<Partial<TerminalKey>>,
): TerminalKey {
  return { ...emptyTerminalKey(), ...key };
}

export function routeTerminalKey(
  state: TerminalUiState,
  input: string,
  key: TerminalKey,
  pendingInputCount = 0,
): TerminalIntent | undefined {
  const { mode } = state;
  let intent: TerminalIntent | undefined;
  switch (mode.kind) {
    case "workspace_trust":
      if (!mode.submitting) {
        if (!key.ctrl && !key.meta && (input === "1" || input === "2")) {
          intent = { type: "selection.set", selected: Number(input) - 1 };
        } else if (key.escape) {
          intent = { type: "trust.deny" };
        } else {
          intent = routeSelectionKey(key, true);
        }
      }
      break;
    case "state_reset":
      if (!mode.submitting) {
        if (key.escape) intent = { type: "state_reset.deny" };
        else intent = routeSelectionKey(key, true);
      }
      break;
    case "fatal":
      intent = routeSelectionKey(key, true);
      break;
    case "secret":
      if (!mode.submitting) {
        if (key.escape) intent = { type: "mode.cancel" };
        else if (key.return) intent = { type: "secret.submit" };
        else if (key.backspace || key.delete)
          intent = { type: "secret.backspace" };
        else if (!key.ctrl && !key.meta && input)
          intent = { type: "secret.insert", text: input };
      }
      break;
    case "approval":
      if (!mode.submitting) {
        if (mode.exitSelection !== undefined) {
          if (key.escape || (key.return && mode.exitSelection === 0)) {
            intent = { type: "recovery.options", selected: undefined };
          } else if (key.upArrow || key.downArrow) {
            intent = {
              type: "recovery.options",
              selected: mode.exitSelection === 0 ? 1 : 0,
            };
          } else if (key.return) intent = { type: "recovery.exit" };
          break;
        }
        intent = routeSelectionKey(key, true);
        if (key.escape) {
          const action = escapeAction(mode.interaction);
          if (action === "exit options")
            intent = { type: "recovery.options", selected: 0 };
          if (action === "deny") intent = { type: "approval.deny" };
        } else if (key.leftArrow || key.rightArrow || key.home || key.end) {
          const last =
            approvalPages(mode.interaction, state.composer.viewport.width)
              .length - 1;
          const current = Math.min(mode.reviewPage ?? 0, last);
          const page = key.home
            ? 0
            : key.end
              ? last
              : current + (key.leftArrow ? -1 : 1);
          if (last > 0)
            intent = {
              type: "approval.review",
              page: Math.max(0, Math.min(page, last)),
            };
        }
      }
      break;
    case "picker":
      if (!mode.submitting) {
        intent = routeSelectionKey(key, mode.blocking);
        if (
          intent?.type === "selection.confirm" &&
          mode.selection.options[mode.selected]?.disabled
        ) {
          intent = undefined;
        }
      }
      break;
    case "command_menu":
      if (key.upArrow) intent = { type: "selection.move", delta: -1 };
      else if (key.downArrow) intent = { type: "selection.move", delta: 1 };
      else if (key.tab) intent = { type: "command.complete" };
      else if (key.return) intent = { type: "selection.confirm" };
      else if (key.escape) intent = { type: "mode.cancel" };
      else {
        const mapped = mapComposerKey(input, key, false);
        if (mapped?.type === "edit") {
          intent = { type: "composer.edit", action: mapped.action };
        }
      }
      break;
    case "composer": {
      if (state.composerSubmitting) break;
      if (key.pageUp || (key.ctrl && input.toLowerCase() === "b"))
        return { type: "history.open" };
      if (
        key.upArrow &&
        state.composer.value.length === 0 &&
        pendingInputCount > 0
      ) {
        intent = { type: "queue.recall" };
        break;
      }
      const mapped = mapComposerKey(
        input,
        key,
        state.composer.value.length === 0,
      );
      if (mapped?.type === "edit") {
        intent = { type: "composer.edit", action: mapped.action };
      } else if (mapped?.type === "submit") {
        intent = { type: "composer.submit" };
      }
      break;
    }
  }

  if (intent) return intent;
  const control = key.ctrl ? input.toLowerCase() : "";
  if (control === "o") return { type: "details.toggle" };
  return control === "c" || control === "d"
    ? { type: "lifecycle.evaluate", input }
    : undefined;
}

function routeSelectionKey(
  key: TerminalKey,
  blocking: boolean,
): TerminalIntent | undefined {
  if (key.upArrow) return { type: "selection.move", delta: -1 };
  if (key.downArrow) return { type: "selection.move", delta: 1 };
  if (key.return) return { type: "selection.confirm" };
  if (key.escape && !blocking) return { type: "mode.cancel" };
  return undefined;
}
