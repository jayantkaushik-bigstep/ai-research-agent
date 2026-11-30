import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import type { ReactNode } from "react";

import type { Analysis } from "../api/analysis";
import type { ReportSection } from "../api/reports";
import { RefChips, SentimentChip } from "./AnalysisRefs";
import { isSentiment, labelSort, sectionKey, sourceMarker, type ReportRefs } from "./reportRefs";

function Row({ label, chip, children }: { label: ReactNode; chip: ReactNode; children: ReactNode }) {
  return (
    <Box component="li" sx={{ mb: 1.5 }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
        {label}
        {chip}
      </Box>
      {children}
    </Box>
  );
}

const listSx = { listStyle: "none", p: 0, m: 0 } as const;

/**
 * Overall, per-section and per-source sentiment, each with its justification. Sections follow
 * the report's order; sentiments for sections or sources the report doesn't have are skipped.
 * All text is plain text (Contract 4): rationales are LLM output.
 */
export function SentimentPanel({
  analysis,
  sections,
  refs,
}: {
  analysis: Analysis;
  /** The report's sections, in outline order. */
  sections: ReportSection[];
  refs: ReportRefs;
}) {
  const bySection = new Map(
    analysis.sections.filter((s) => isSentiment(s.sentiment)).map((s) => [sectionKey(s.section_id), s]),
  );
  const sectionRows = sections.flatMap((section) => {
    const sentiment = bySection.get(sectionKey(section.id));
    return sentiment ? [{ section, sentiment }] : [];
  });
  const sourceRows = analysis.sources
    .filter((s) => isSentiment(s.sentiment) && refs.sources.has(s.label))
    .sort(labelSort);
  const overall =
    analysis.overall && isSentiment(analysis.overall.sentiment) ? analysis.overall : null;

  return (
    <Box component="section" aria-labelledby="sentiment-heading" sx={{ mb: 3 }}>
      <Typography id="sentiment-heading" variant="h6" component="h3" gutterBottom>
        Sentiment
      </Typography>

      {overall ? (
        <Box sx={{ mb: 2 }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography sx={{ fontWeight: 600 }}>Overall</Typography>
            <SentimentChip sentiment={overall.sentiment} />
          </Box>
          <Typography sx={{ mt: 0.5 }}>{overall.justification}</Typography>
        </Box>
      ) : (
        <Typography color="text.secondary" sx={{ mb: 2 }}>
          No overall sentiment.
        </Typography>
      )}

      {sectionRows.length > 0 && (
        <>
          <Typography variant="subtitle1" component="h4" sx={{ fontWeight: 600 }}>
            By section
          </Typography>
          <Box component="ul" aria-label="Sentiment by section" sx={listSx}>
            {sectionRows.map(({ section, sentiment }) => (
              <Row
                key={section.id}
                label={<RefChips sectionIds={[section.id]} refs={refs} />}
                chip={<SentimentChip sentiment={sentiment.sentiment} />}
              >
                <Typography variant="body2">{sentiment.rationale}</Typography>
              </Row>
            ))}
          </Box>
        </>
      )}

      {sourceRows.length > 0 && (
        <>
          <Typography variant="subtitle1" component="h4" sx={{ fontWeight: 600 }}>
            By source
          </Typography>
          <Box component="ul" aria-label="Sentiment by source" sx={listSx}>
            {sourceRows.map((sentiment) => {
              const source = refs.sources.get(sentiment.label);
              return (
                <Row
                  key={sentiment.label}
                  label={
                    <>
                      <RefChips sourceLabels={[sentiment.label]} refs={refs} />
                      <Typography variant="body2" component="span">
                        {source?.title || source?.domain || sourceMarker(sentiment.label)}
                      </Typography>
                    </>
                  }
                  chip={<SentimentChip sentiment={sentiment.sentiment} />}
                >
                  <Typography variant="body2">{sentiment.rationale}</Typography>
                </Row>
              );
            })}
          </Box>
        </>
      )}
    </Box>
  );
}
