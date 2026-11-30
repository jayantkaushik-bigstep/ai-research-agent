import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { useMemo, useState } from "react";
import Markdown, { type Components } from "react-markdown";

import type { ReportSection, ReportSource } from "../api/reports";
import { CitationPopover } from "./CitationPopover";
import {
  ALLOWED_ELEMENTS,
  CITATION_PROP,
  UNVERIFIED_PROP,
  rehypeReportMarks,
  remarkDropDefinitions,
  visuallyHidden,
} from "./markdown";
import { VersionDrawer } from "./VersionDrawer";

const STATUS_NOTES: Partial<Record<ReportSection["status"], string>> = {
  insufficient_sources: "Not enough usable sources were found for this section.",
  weak: "Few sentences in this section survived citation checks.",
};

/** One report section: safe markdown with citation popovers, unverified claims marked. */
export function SectionView({
  reportId,
  section,
  sourcesByLabel,
}: {
  reportId: string;
  section: ReportSection;
  sourcesByLabel: Map<string, ReportSource>;
}) {
  const [historyOpen, setHistoryOpen] = useState(false);
  const titleId = `section-${section.id}-title`;
  // One row per (sentence, source), so a sentence citing two sources can appear twice.
  const unverified = [
    ...new Set(
      section.claims.filter((claim) => claim.verdict === "unverified").map((c) => c.sentence),
    ),
  ];

  const cited = useMemo(() => new Set(section.source_labels), [section.source_labels]);
  const components = useMemo<Components>(
    () => ({
      sup({ node, children }) {
        const n = node?.properties?.[CITATION_PROP];
        if (typeof n !== "string") return <sup>{children}</sup>;
        // Contract 1: a marker links only to a source this section actually cites.
        const label = `S${n}`;
        const source = cited.has(label) ? sourcesByLabel.get(label) : undefined;
        return <CitationPopover n={n} source={source} />;
      },
      mark({ node, children }) {
        if (node?.properties?.[UNVERIFIED_PROP] !== "unverified") return <>{children}</>;
        return (
          <Box
            component="mark"
            title="This claim could not be verified against its source"
            sx={{
              bgcolor: "warning.light",
              color: "inherit",
              textDecoration: "underline dotted",
              px: 0.25,
            }}
          >
            {children}
            <Box component="span" sx={visuallyHidden}>
              {" "}
              (unverified claim)
            </Box>
          </Box>
        );
      },
    }),
    [sourcesByLabel, cited],
  );

  const statusNote = STATUS_NOTES[section.status];
  return (
    <Box component="section" aria-labelledby={titleId} sx={{ mb: 4 }}>
      <Box sx={{ display: "flex", alignItems: "baseline", gap: 2, flexWrap: "wrap" }}>
        <Typography id={titleId} variant="h5" component="h2">
          {section.title}
        </Typography>
        <Typography variant="body2" color="text.secondary">
          Version {section.version}
        </Typography>
        <Button
          size="small"
          onClick={() => setHistoryOpen(true)}
          aria-label={`Version history for ${section.title}`}
        >
          History
        </Button>
      </Box>

      {statusNote && (
        <Alert severity="info" role="note" sx={{ my: 1 }}>
          {statusNote}
        </Alert>
      )}

      {unverified.length > 0 && (
        <Alert severity="warning" role="note" sx={{ my: 1 }}>
          {unverified.length === 1
            ? "1 claim in this section could not be verified:"
            : `${unverified.length} claims in this section could not be verified:`}
          <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
            {unverified.map((sentence) => (
              <li key={sentence}>{sentence}</li>
            ))}
          </Box>
        </Alert>
      )}

      {section.content.trim() === "" ? (
        <Typography color="text.secondary" sx={{ mt: 1 }}>
          No content yet.
        </Typography>
      ) : (
        <Typography component="div" sx={{ "& p": { my: 1.5 }, "& pre": { overflowX: "auto" } }}>
          <Markdown
            skipHtml
            allowedElements={ALLOWED_ELEMENTS}
            unwrapDisallowed
            remarkPlugins={[remarkDropDefinitions]}
            rehypePlugins={[[rehypeReportMarks, { unverified }]]}
            components={components}
          >
            {section.content}
          </Markdown>
        </Typography>
      )}

      <VersionDrawer
        reportId={reportId}
        sectionId={section.id}
        sectionTitle={section.title}
        open={historyOpen}
        onClose={() => setHistoryOpen(false)}
      />
    </Box>
  );
}
