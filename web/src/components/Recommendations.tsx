import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import type { Recommendations as RecommendationGroups } from "../api/analysis";
import { RefChips } from "./AnalysisRefs";
import type { ReportRefs } from "./reportRefs";

const GROUPS: { key: keyof RecommendationGroups; title: string }[] = [
  { key: "takeaways", title: "Key takeaways" },
  { key: "opportunities", title: "Opportunities" },
  { key: "risks", title: "Risks" },
  { key: "next_steps", title: "Next steps" },
];

/**
 * Takeaways, opportunities, risks and next steps. Each item shows the sections and sources it
 * rests on as chips that scroll there; refs the report doesn't have are left out. Item text is
 * LLM output, rendered as plain text (Contract 4).
 */
export function Recommendations({
  recommendations,
  refs,
}: {
  recommendations: RecommendationGroups;
  refs: ReportRefs;
}) {
  const groups = GROUPS.map((group) => ({
    ...group,
    items: (recommendations[group.key] ?? []).filter((item) => item.text.trim() !== ""),
  })).filter((group) => group.items.length > 0);

  return (
    <Box component="section" aria-labelledby="recommendations-heading">
      <Typography id="recommendations-heading" variant="h6" component="h3" gutterBottom>
        Recommendations
      </Typography>
      {groups.length === 0 && <Typography color="text.secondary">No recommendations.</Typography>}
      {groups.map((group) => {
        const headingId = `recommendations-${group.key}`;
        return (
          <Box key={group.key} sx={{ mb: 2 }}>
            <Typography id={headingId} variant="subtitle1" component="h4" sx={{ fontWeight: 600 }}>
              {group.title}
            </Typography>
            <Box component="ul" aria-labelledby={headingId} sx={{ m: 0, pl: 2.5 }}>
              {group.items.map((item, index) => (
                <Box component="li" key={index} sx={{ mb: 1 }}>
                  <Typography>{item.text}</Typography>
                  <RefChips
                    sectionIds={item.section_ids}
                    sourceLabels={item.source_labels}
                    refs={refs}
                  />
                </Box>
              ))}
            </Box>
          </Box>
        );
      })}
    </Box>
  );
}
