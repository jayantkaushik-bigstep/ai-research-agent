import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import { alpha } from "@mui/material/styles";
import Typography from "@mui/material/Typography";
import { useMemo, useRef, useState } from "react";
import Markdown, { type Components } from "react-markdown";

import type { ReportSection, ReportSource } from "../api/reports";
import { CitationPopover } from "./CitationPopover";
import { FeedbackBox } from "./FeedbackBox";
import {
  ALLOWED_ELEMENTS,
  CITATION_PROP,
  UNVERIFIED_PROP,
  rehypeReportMarks,
  remarkDropDefinitions,
  visuallyHidden,
} from "./markdown";
import { sectionTargetId } from "./reportRefs";
import { VersionDrawer } from "./VersionDrawer";

const STATUS_NOTES: Partial<Record<ReportSection["status"], string>> = {
  weak: "Few sentences in this section survived citation checks.",
};

/**
 * One report section: safe markdown with citation popovers, unverified claims marked, and a
 * "Request change" box that sends feedback for this section only.
 */
export function SectionView({
  reportId,
  section,
  sourcesByLabel,
  requestChange = "hidden",
  revising = false,
  onFeedbackSent,
}: {
  reportId: string;
  section: ReportSection;
  sourcesByLabel: Map<string, ReportSource>;
  /** "disabled" while the report can't take feedback right now (another change is running). */
  requestChange?: "enabled" | "disabled" | "hidden";
  /** This section is one the current revision is rewriting. */
  revising?: boolean;
  /** Called once the server accepted this section's change request. */
  onFeedbackSent?: () => void;
}) {
  const [historyOpen, setHistoryOpen] = useState(false);
  const [requestOpen, setRequestOpen] = useState(false);
  const requestButton = useRef<HTMLButtonElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const titleId = sectionTargetId(section.id);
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
              // A soft tint plus a dotted amber underline: flagged, but the text stays readable.
              bgcolor: (t) => alpha(t.palette.warning.main, t.palette.mode === "dark" ? 0.16 : 0.2),
              color: "inherit",
              textDecoration: "underline dotted",
              textDecorationColor: (t) => t.palette.warning.main,
              textUnderlineOffset: "3px",
              borderRadius: 0.5,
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
    <Box
      component="section"
      aria-labelledby={titleId}
      aria-busy={revising || undefined}
      sx={{ mb: 4 }}
    >
      <Box sx={{ display: "flex", alignItems: "baseline", gap: 2, flexWrap: "wrap" }}>
        <Typography id={titleId} ref={heading} tabIndex={-1} variant="h5" component="h2">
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
        {requestChange !== "hidden" && (
          <Button
            ref={requestButton}
            size="small"
            onClick={() => setRequestOpen((open) => !open)}
            disabled={requestChange === "disabled" && !requestOpen}
            aria-label={`Request change to ${section.title}`}
            aria-expanded={requestOpen}
          >
            Request change
          </Button>
        )}
        {revising && (
          <Box role="status" sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <CircularProgress size={16} aria-hidden="true" />
            <Typography variant="body2" color="text.secondary">
              Revising…
            </Typography>
          </Box>
        )}
      </Box>

      {requestOpen && requestChange !== "hidden" && (
        <Box sx={{ my: 2 }}>
          <FeedbackBox
            reportId={reportId}
            section={section}
            disabled={requestChange === "disabled"}
            onSent={() => {
              setRequestOpen(false);
              onFeedbackSent?.();
              // The page now locks "Request change", so focus goes back to the section itself.
              heading.current?.focus();
            }}
            onCancel={() => {
              setRequestOpen(false);
              requestButton.current?.focus();
            }}
          />
        </Box>
      )}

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
