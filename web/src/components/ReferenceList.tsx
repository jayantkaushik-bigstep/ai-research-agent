import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import type { ReportSource } from "../api/reports";
import { labelNumber, safeHttpUrl } from "./markdown";
import { sourceTargetId } from "./reportRefs";

/**
 * The report's cited sources, ordered by label. Labels are stable and may have gaps after a
 * revision, so each item shows its own `[n]` instead of relying on list numbering.
 */
export function ReferenceList({ sources }: { sources: ReportSource[] }) {
  const ordered = [...sources].sort((a, b) => labelNumber(a.label) - labelNumber(b.label));
  return (
    <Box component="section" aria-labelledby="references-heading" sx={{ mt: 4 }}>
      <Typography id="references-heading" variant="h5" component="h2" gutterBottom>
        References
      </Typography>
      {ordered.length === 0 ? (
        <Typography color="text.secondary">No sources cited.</Typography>
      ) : (
        <Box component="ul" sx={{ listStyle: "none", p: 0, m: 0 }}>
          {ordered.map((source) => {
            const href = safeHttpUrl(source.url);
            return (
              <Box
                component="li"
                key={source.id}
                id={sourceTargetId(source.label)}
                // Focus target for analysis refs (RP-38), which scroll here.
                tabIndex={-1}
                sx={{ mb: 1.5 }}
              >
                <Typography component="span" sx={{ fontWeight: 600, mr: 1 }}>
                  [{source.label.replace(/^S/, "")}]
                </Typography>
                <Typography component="span">{source.title || source.domain}</Typography>
                <Typography
                  variant="body2"
                  color="text.secondary"
                  sx={{ wordBreak: "break-all" }}
                >
                  {source.domain} ·{" "}
                  {href ? (
                    <Link href={href} target="_blank" rel="noopener noreferrer">
                      {source.url}
                    </Link>
                  ) : (
                    source.url
                  )}
                </Typography>
              </Box>
            );
          })}
        </Box>
      )}
    </Box>
  );
}
