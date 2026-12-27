import { Box, Text } from "ink";

import type { ChangeDelta } from "../../transcript/model.js";
import { visibleControls } from "../../layout/literal.js";
import { terminalDisplayWidth } from "../../layout/width.js";
import { ExpandableDetails } from "../results/index.js";
import { useTheme } from "../theme.js";

export function ChangeSummary({
  changes,
  lifecycle,
  unlinkedId,
  expanded,
  width,
}: {
  readonly changes: readonly ChangeDelta[];
  readonly lifecycle?: string;
  readonly unlinkedId?: string;
  readonly expanded: boolean;
  readonly width: number;
}) {
  const theme = useTheme();
  const occurrences = new Map<string, number>();
  const rows = changes.map((change) => {
    const occurrence = (occurrences.get(change.path) ?? 0) + 1;
    occurrences.set(change.path, occurrence);
    return {
      key: `${occurrence}:${change.path}`,
      change,
      path: visibleControls(change.path),
    };
  });
  const pathWidth = Math.min(
    Math.max(0, ...rows.map((row) => terminalDisplayWidth(row.path))),
    Math.max(1, width - 28),
  );
  return (
    <ExpandableDetails
      expanded={expanded}
      summary={
        <Text color={theme.secondary}>
          ◇{" "}
          {changes.length === 0
            ? "No recorded file changes"
            : formatChangeCount(changes)}{" "}
          {changes.length === 0
            ? null
            : lifecycle === "undone"
              ? "undone"
              : lifecycle === "open"
                ? "pending"
                : "changed"}
          {unlinkedId && (
            <Text color={theme.warning}>
              {" "}
              · No linked tool activity · /diff {visibleControls(unlinkedId)}
            </Text>
          )}
        </Text>
      }
    >
      <Box flexDirection="column">
        {rows.map(({ change, path, key }) => (
          <Box key={key}>
            <Text color={theme.muted}>
              {"  "}
              {padPath(path, pathWidth)} {"  "}
            </Text>
            <ChangeDetail change={change} />
          </Box>
        ))}
      </Box>
    </ExpandableDetails>
  );
}

export function formatChangeCount(changes: readonly ChangeDelta[]): string {
  const paths = new Set(changes.map((change) => change.path));
  if (paths.size < changes.length)
    return `${changes.length} segments · ${countLabel(paths.size, "path")}`;
  const files = changes.filter(
    (change) => change.kind === "text_file" || change.kind === "binary_file",
  ).length;
  const directories = changes.filter(
    (change) => change.kind === "directory",
  ).length;
  const symlinks = changes.filter((change) => change.kind === "symlink").length;
  return [
    countLabel(files, "file"),
    countLabel(directories, "directory"),
    countLabel(symlinks, "symlink"),
  ]
    .filter((value): value is string => value !== undefined)
    .join(" · ");
}

function ChangeDetail({ change }: { readonly change: ChangeDelta }) {
  const theme = useTheme();
  switch (change.kind) {
    case "text_file":
      return (
        <Text>
          <Text color={theme.success}>+{change.additions}</Text>{" "}
          <Text color={theme.danger}>-{change.deletions}</Text>
        </Text>
      );
    case "binary_file":
      return (
        <Text color={theme.muted}>
          Binary {change.before_bytes} → {change.after_bytes} bytes
        </Text>
      );
    case "directory":
      return <Text color={theme.muted}>Directory {change.change_kind}</Text>;
    case "symlink":
      return <Text color={theme.muted}>Symlink {change.change_kind}</Text>;
  }
}

function countLabel(count: number, singular: string): string | undefined {
  if (count === 0) return undefined;
  return `${count} ${singular}${count === 1 ? "" : "s"}`;
}

function padPath(path: string, width: number): string {
  return path + " ".repeat(Math.max(0, width - terminalDisplayWidth(path)));
}
