import { Box, Text } from "ink";

import { MarkdownBlock } from "../../../markdown/MarkdownBlock.js";
import type { TranscriptBlock } from "../../../transcript/model.js";
import { ActivityLine } from "../../activity/ActivityLine.js";
import { CommandResultView } from "../../CommandResultView.js";
import { useTheme } from "../../theme.js";
import { ChangeSummary } from "../ChangeSummary.js";
import { ToolSequence } from "../ToolSequence.js";
import { Worked } from "../Worked.js";
import { UserLine } from "../UserLine.js";

export function BlockView({
  block,
  width,
  detailsExpanded = false,
  activityShimmer = false,
}: {
  block: TranscriptBlock;
  width: number;
  detailsExpanded?: boolean;
  activityShimmer?: boolean;
}) {
  const theme = useTheme();
  switch (block.kind) {
    case "user":
      return (
        <UserLine
          text={block.text}
          {...(block.status === "failed"
            ? { failure: block.error_message ?? "Turn was not accepted." }
            : {})}
        />
      );
    case "command_input":
      return <UserLine text={block.text} />;
    case "assistant":
      return (
        <Box width={width} flexDirection="column">
          <Box width={width}>
            <Text color={theme.assistant}>● </Text>
            <Box width={Math.max(1, width - 2)}>
              <MarkdownBlock
                source={block.text}
                width={Math.max(1, width - 2)}
              />
            </Box>
          </Box>
          {block.citations && block.citations.length > 0 ? (
            <Box marginLeft={2} flexDirection="column">
              <Text color={theme.muted}>Sources</Text>
              {block.citations.map((citation) => (
                <Text key={citation.id} color={theme.muted}>
                  [{citation.id}] {citation.title} · {citation.url}
                </Text>
              ))}
            </Box>
          ) : null}
        </Box>
      );
    case "direct_command":
      return <Text color={theme.secondary}>$ {block.command}</Text>;
    case "tools":
      return (
        <ToolSequence
          items={block.items}
          width={width}
          expanded={detailsExpanded}
          activityShimmer={activityShimmer}
        />
      );
    case "change":
      return (
        <ChangeSummary
          changes={block.changes}
          lifecycle={block.lifecycle}
          {...(block.audit_missing ? { unlinkedId: block.change_set_id } : {})}
          expanded={detailsExpanded}
          width={width}
        />
      );
    case "thinking":
      if (block.duration_ms === undefined)
        return (
          <Box flexDirection="column">
            <ActivityLine
              state="active"
              marker="✦"
              text="Thinking for"
              {...(block.started_at === undefined
                ? {}
                : { startedAt: block.started_at })}
              shimmer={activityShimmer}
            />
            {block.text ? <Text color={theme.muted}>{block.text}</Text> : null}
          </Box>
        );
      return (
        <Box flexDirection="column">
          <ActivityLine
            state="completed"
            marker="◆"
            text="Thought for"
            durationMs={block.duration_ms}
            shimmer={false}
            hint={detailsExpanded ? "Ctrl+O to collapse" : "Ctrl+O to expand"}
          />
          {detailsExpanded ? (
            <Text color={theme.muted}>{block.text}</Text>
          ) : null}
        </Box>
      );
    case "worked":
      return <Worked durationMs={block.duration_ms} />;
    case "warning":
      if (block.count === 1)
        return <Text color={theme.warning}>Warning · {block.message}</Text>;
      return (
        <Box flexDirection="column">
          <Text color={theme.warning}>
            × {block.count} UI diagnostic · Ctrl+O to expand
          </Text>
          {detailsExpanded ? (
            <Text color={theme.muted}>
              {block.code} · {block.message}
            </Text>
          ) : null}
        </Box>
      );
    case "status":
      return <Text color={theme.muted}>{block.message}</Text>;
    case "command_result":
      return (
        <CommandResultView
          presentation={block.presentation}
          width={width}
          detailsExpanded={detailsExpanded}
        />
      );
    case "error":
      return <Text color={theme.danger}>Error · {block.message}</Text>;
    case "omitted_history":
      return <Text dimColor>{block.message}</Text>;
  }
}
