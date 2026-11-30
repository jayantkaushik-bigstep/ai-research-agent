import Alert from "@mui/material/Alert";
import CircularProgress from "@mui/material/CircularProgress";
import Typography from "@mui/material/Typography";
import { useMemo } from "react";
import { useParams } from "react-router";

import { useGetReportQuery } from "../api/reports";
import { ChatWindow } from "../components/ChatWindow";
import { ReferenceList } from "../components/ReferenceList";
import { SectionView } from "../components/SectionView";

/** A research report: sections in outline order, the cited sources, then chat about it. */
export function Report() {
  const { reportId = "" } = useParams();
  // currentData, not data: while another report loads, don't show the previous one.
  const { currentData: report, error, isLoading, isFetching } = useGetReportQuery(reportId, {
    skip: !reportId,
  });

  const sourcesByLabel = useMemo(
    () => new Map((report?.sources ?? []).map((source) => [source.label, source])),
    [report],
  );
  const sections = useMemo(
    () => [...(report?.sections ?? [])].sort((a, b) => a.position - b.position),
    [report],
  );

  if (!report && (isLoading || isFetching)) return <CircularProgress aria-label="Loading report" />;
  if (!report) {
    const notFound = !reportId || (error && "status" in error && error.status === 404);
    const message = notFound ? "Report not found." : "Could not load the report.";
    return <Alert severity="error">{message}</Alert>;
  }

  return (
    <>
      <Typography variant="h4" component="h1" gutterBottom>
        {report.topic}
      </Typography>
      {sections.map((section) => (
        <SectionView
          key={section.id}
          reportId={report.id}
          section={section}
          sourcesByLabel={sourcesByLabel}
        />
      ))}
      <ReferenceList sources={report.sources} />
      {/* Chat needs the finished sections to ingest (RP-43). */}
      {(report.status === "awaiting_feedback" || report.status === "done") && (
        <ChatWindow reportId={report.id} />
      )}
    </>
  );
}
