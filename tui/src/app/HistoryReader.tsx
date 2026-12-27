import { Box, Text, useWindowSize } from "ink";
import { useEffect, useMemo, useRef, useState } from "react";

import type { CommandController } from "../commands/controller.js";
import { TerminalInput } from "../interaction/TerminalInput.js";
import { classifyTerminalActionError } from "../interaction/action-errors.js";
import type { TerminalKey } from "../interaction/key-router.js";
import { visibleControls } from "../layout/literal.js";
import type { MethodValue } from "../protocol/methods.js";
import { historyRows, isEarlierPage } from "../transcript/history.js";

type ThreadPage = MethodValue["thread.read"];
interface Position {
  readonly before: number;
  readonly newer: readonly number[];
  readonly fromBottom: boolean;
}

export function HistoryReader({
  controller,
  thread,
  before,
  columns,
  onClose,
  reportFatal,
}: {
  readonly controller: CommandController;
  readonly thread: ThreadPage["view"]["thread"];
  readonly before: number;
  readonly columns: number;
  readonly onClose: () => void;
  readonly reportFatal: (error: unknown) => void;
}) {
  const [position, setPosition] = useState<Position>({
    before,
    newer: [],
    fromBottom: true,
  });
  const [page, setPage] = useState<ThreadPage>();
  const [error, setError] = useState<string>();
  const [offset, setOffset] = useState<number>();
  const fatal = useRef(reportFatal);
  fatal.current = reportFatal;
  const { rows } = useWindowSize();
  const height = Math.max(1, (rows || 24) - 3);
  const lines = useMemo(
    () => (page ? historyRows(page, columns) : []),
    [page, columns],
  );
  const last = Math.max(0, lines.length - height);
  const top = Math.min(last, offset ?? (position.fromBottom ? last : 0));

  useEffect(() => {
    let active = true;
    void controller
      .earlier(thread.id, position.before)
      .then((result) => {
        if (!active) return;
        if (!result.ok) {
          setError(result.error.message);
          return;
        }
        if (
          !isEarlierPage(
            result.value,
            thread.id,
            thread.workspace_key,
            position.before,
          )
        ) {
          setError(
            "History page did not match the requested thread or cursor.",
          );
          return;
        }
        setPage(result.value);
      })
      .catch((cause) => {
        if (!active) return;
        const failure = classifyTerminalActionError(cause);
        if (failure.kind === "fatal") fatal.current(failure.error);
        else setError(failure.message);
      });
    return () => {
      active = false;
    };
  }, [controller, thread.id, thread.workspace_key, position]);

  function navigate(next: Position) {
    setPage(undefined);
    setError(undefined);
    setOffset(undefined);
    setPosition(next);
  }
  function input(value: string, key: TerminalKey) {
    if (key.escape || (key.ctrl && value === "c")) {
      onClose();
      return;
    }
    if (error && key.return) {
      navigate({ ...position });
      return;
    }
    if (!page) return;
    if (key.upArrow || key.pageUp || (key.ctrl && value === "b")) {
      if (top > 0) setOffset(Math.max(0, top - (key.upArrow ? 1 : height)));
      else if (page.has_more && page.next_before_sequence) {
        navigate({
          before: page.next_before_sequence,
          newer: [...position.newer, position.before],
          fromBottom: true,
        });
      }
    } else if (key.downArrow || key.pageDown || (key.ctrl && value === "f")) {
      if (top < last)
        setOffset(Math.min(last, top + (key.downArrow ? 1 : height)));
      else {
        const cursor = position.newer.at(-1);
        if (cursor)
          navigate({
            before: cursor,
            newer: position.newer.slice(0, -1),
            fromBottom: false,
          });
        else onClose();
      }
    }
  }
  const entries = page?.view.entries;
  return (
    <Box flexDirection="column">
      <TerminalInput onInput={input} />
      <Text bold wrap="truncate-end">
        {entries
          ? `Earlier entries #${entries[0]?.sequence}–#${entries.at(-1)?.sequence} · ${top + 1}–${Math.min(top + height, lines.length)}/${lines.length}`
          : "Earlier entries"}
      </Text>
      {page ? (
        <Text>{lines.slice(top, top + height).join("\n")}</Text>
      ) : (
        <Text wrap="truncate-end">
          {error ? visibleControls(error) : "Loading history…"}
        </Text>
      )}
      <Text dimColor wrap="truncate-end">
        {error
          ? "Esc back · Enter retry"
          : page
            ? "Esc back · ↑↓ lines · PgUp/PgDn or Ctrl+B/F"
            : "Esc back"}
      </Text>
    </Box>
  );
}
