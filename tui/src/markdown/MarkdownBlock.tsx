import { Box, Text } from "ink";
import type { ReactNode } from "react";

import {
  expandTabs,
  padColumns,
  terminalDisplayWidth,
} from "../layout/width.js";
import { wrapLiteral } from "../layout/wrap-literal.js";
import { useTheme } from "../components/theme.js";
import type { MarkdownInline, MarkdownNode } from "./model.js";
import { parseTerminalMarkdown } from "./parse.js";

export function MarkdownBlock({
  source,
  width,
}: {
  source: string;
  width: number;
}) {
  const theme = useTheme();
  const nodes = parseTerminalMarkdown(source);
  return (
    <Box flexDirection="column" width={Math.max(1, width)}>
      {withStableKeys(nodes, (node) => JSON.stringify(node)).map((entry) => (
        <MarkdownNodeView
          key={entry.key}
          node={entry.value}
          width={width}
          accent={theme.primary}
          muted={theme.muted}
        />
      ))}
    </Box>
  );
}

function MarkdownNodeView({
  node,
  width,
  accent,
  muted,
}: {
  node: MarkdownNode;
  width: number;
  accent: string;
  muted: string;
}) {
  switch (node.kind) {
    case "heading":
      return (
        <Text bold color={accent} wrap="wrap">
          {renderInline(node.children, muted)}
        </Text>
      );
    case "paragraph":
      return <Text wrap="wrap">{renderInline(node.children, muted)}</Text>;
    case "list":
      return (
        <Box flexDirection="column">
          {withStableKeys(node.items, (item) => JSON.stringify(item)).map(
            (entry) => (
              <Box key={entry.key} width={Math.max(1, width)}>
                <Text>
                  {node.ordered ? `${node.start + entry.position}. ` : "• "}
                </Text>
                <Text wrap="wrap">{renderInline(entry.value, muted)}</Text>
              </Box>
            ),
          )}
        </Box>
      );
    case "quote":
      return (
        <Box>
          <Text color={muted}>│ </Text>
          <Box flexDirection="column" width={Math.max(1, width - 2)}>
            {withStableKeys(node.children, (child) =>
              JSON.stringify(child),
            ).map((entry) => (
              <MarkdownNodeView
                key={entry.key}
                node={entry.value}
                width={Math.max(1, width - 2)}
                accent={accent}
                muted={muted}
              />
            ))}
          </Box>
        </Box>
      );
    case "code":
      return (
        <Box flexDirection="column">
          {node.language ? <Text color={muted}>{node.language}</Text> : null}
          <Text color={muted} wrap="wrap">
            {node.text}
          </Text>
        </Box>
      );
    case "rule":
      return <Text color={muted}>{"-".repeat(Math.max(3, width))}</Text>;
    case "math":
      return <Text color={accent}>{node.text}</Text>;
    case "table": {
      const lines = renderTable(node, width);
      return (
        <Box flexDirection="column">
          {withStableKeys(lines, (line) => line).map(({ key, value }) => (
            <Text key={key}>{value}</Text>
          ))}
        </Box>
      );
    }
  }
}

function renderInline(
  nodes: readonly MarkdownInline[],
  muted: string,
): ReactNode[] {
  return nodes.map((node, index) => {
    const key = `${node.kind}:${index}`;
    switch (node.kind) {
      case "text":
        return node.text;
      case "strong":
        return (
          <Text key={key} bold>
            {renderInline(node.children, muted)}
          </Text>
        );
      case "emphasis":
        return (
          <Text key={key} italic>
            {renderInline(node.children, muted)}
          </Text>
        );
      case "deleted":
        return (
          <Text key={key} strikethrough>
            {renderInline(node.children, muted)}
          </Text>
        );
      case "inline_code":
        return (
          <Text key={key} color={muted}>
            {node.text}
          </Text>
        );
      case "math":
        return (
          <Text key={key} color={muted}>
            {node.text}
          </Text>
        );
      case "link":
        return (
          <Text key={key} underline>
            {renderInline(node.children, muted)} ({node.href})
          </Text>
        );
      case "break":
        return "\n";
    }
    node satisfies never;
    return null;
  });
}

function renderTable(
  node: Extract<MarkdownNode, { kind: "table" }>,
  width: number,
): readonly string[] {
  const rows = [node.header, ...node.rows].map((row) =>
    row.map((cell) => expandTabs(inlineText(cell))),
  );
  const sizes: number[] = [];
  for (const row of rows) {
    row.forEach((cell, column) => {
      sizes[column] = Math.max(sizes[column] ?? 1, terminalDisplayWidth(cell));
    });
  }
  const naturalWidth =
    sizes.reduce((total, size) => total + size, 0) + 3 * sizes.length + 1;
  // Reserve the existing narrow-screen margin. When a table fits, a long
  // column may use its full natural width, even if other columns are short.
  if (naturalWidth + 4 >= width) {
    const labels = rows[0] ?? [];
    if (rows.length === 1) return wrapLiteral(labels.join(" | "), width);
    return rows
      .slice(1)
      .flatMap((row, rowIndex) => [
        ...(rowIndex === 0 ? [] : [""]),
        ...row.flatMap((value, column) =>
          wrapLiteral(
            `${labels[column] || `Column ${column + 1}`}: ${value}`,
            width,
          ),
        ),
      ]);
  }
  const line = (row: readonly string[]) =>
    `| ${sizes.map((size, column) => padColumns(row[column] ?? "", size)).join(" | ")} |`;
  const divider = `|-${sizes.map((size) => "-".repeat(size)).join("-|-")}-|`;
  return [line(rows[0] ?? []), divider, ...rows.slice(1).map(line)];
}

function inlineText(nodes: readonly MarkdownInline[]): string {
  return nodes
    .map((node): string => {
      if (
        node.kind === "text" ||
        node.kind === "inline_code" ||
        node.kind === "math"
      )
        return node.text;
      if (node.kind === "break") return " ";
      return inlineText(node.children);
    })
    .join("");
}

function withStableKeys<T>(
  values: readonly T[],
  signature: (value: T) => string,
): readonly {
  readonly key: string;
  readonly value: T;
  readonly position: number;
}[] {
  const occurrences = new Map<string, number>();
  return values.map((value, position) => {
    const base = signature(value);
    const occurrence = occurrences.get(base) ?? 0;
    occurrences.set(base, occurrence + 1);
    return { key: `${base}:${occurrence}`, value, position };
  });
}
