import Chip from "@mui/material/Chip";
import Stack from "@mui/material/Stack";

import type { Sentiment } from "../api/analysis";
import {
  goTo,
  sectionKey,
  sectionTargetId,
  sourceMarker,
  sourceTargetId,
  type ReportRefs,
} from "./reportRefs";

const SENTIMENT_LABELS: Record<Sentiment, string> = {
  positive: "Positive",
  neutral: "Neutral",
  negative: "Negative",
};

const SENTIMENT_COLORS = {
  positive: "success",
  neutral: "default",
  negative: "error",
} as const;

/** A sentiment label. The colour only repeats the word, so it never carries meaning alone. */
export function SentimentChip({ sentiment }: { sentiment: Sentiment }) {
  return (
    <Chip
      size="small"
      variant="outlined"
      color={SENTIMENT_COLORS[sentiment]}
      label={SENTIMENT_LABELS[sentiment]}
    />
  );
}

/**
 * Chips that jump to the sections and sources an item rests on. A ref the report doesn't have
 * (a removed section, an unlabelled source) is left out rather than shown as a dead link.
 */
export function RefChips({
  sectionIds = [],
  sourceLabels = [],
  refs,
}: {
  sectionIds?: string[];
  sourceLabels?: string[];
  refs: ReportRefs;
}) {
  const sections = [...new Set(sectionIds.map(sectionKey))]
    .map((key) => refs.sections.get(key))
    .filter((s) => s !== undefined);
  const sources = [...new Set(sourceLabels)]
    .map((label) => refs.sources.get(label))
    .filter((s) => s !== undefined);
  if (sections.length === 0 && sources.length === 0) return null;

  return (
    <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: "wrap", mt: 0.5 }}>
      {sections.map((section) => (
        <Chip
          key={section.id}
          size="small"
          clickable
          label={section.title}
          aria-label={`Go to section: ${section.title}`}
          onClick={() => goTo(sectionTargetId(section.id))}
        />
      ))}
      {sources.map((source) => {
        const name = source.title || source.domain;
        return (
          <Chip
            key={source.label}
            size="small"
            variant="outlined"
            clickable
            label={sourceMarker(source.label)}
            title={name}
            aria-label={`Go to source ${sourceMarker(source.label)}: ${name}`}
            onClick={() => goTo(sourceTargetId(source.label))}
          />
        );
      })}
    </Stack>
  );
}
