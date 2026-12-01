import Alert from "@mui/material/Alert";
import CircularProgress from "@mui/material/CircularProgress";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { useCallback, useMemo, useState } from "react";
import { useParams } from "react-router";

import { errorMessage, formatResetTime, quotaResetAt } from "../api/errors";
import {
  ACTIVE_POLL_MS,
  isActive,
  type Outline,
  type ReportStatus,
  revisingSectionIds,
  useApproveOutlineMutation,
  useGetReportQuery,
} from "../api/reports";
import { AnalysisPanel } from "../components/AnalysisPanel";
import { ChatWindow } from "../components/ChatWindow";
import { FeedbackBox, FinalizeButton } from "../components/FeedbackBox";
import { OutlineEditor } from "../components/OutlineEditor";
import { ProgressTimeline } from "../components/ProgressTimeline";
import { ReferenceList } from "../components/ReferenceList";
import { SectionView } from "../components/SectionView";

/** Before the first draft is written: the run's live progress (and Retry, once it failed). */
const RUN_STATUSES: ReadonlySet<ReportStatus> = new Set([
  "queued",
  "planning",
  "awaiting_outline",
  "researching",
  "failed",
]);

/**
 * The planned outline, to edit and approve (RP-59). Research starts once it's approved: the API
 * sets the report `researching` in the same transaction, so the refetch hides this box.
 */
function OutlineReview({ reportId, outline }: { reportId: string; outline: Outline }) {
  const [approveOutline, approval] = useApproveOutlineMutation();
  const resetAt = quotaResetAt(approval.error);
  return (
    <Paper variant="outlined" component="section" aria-label="Outline" sx={{ p: 2, mb: 4 }}>
      <Typography variant="h5" component="h2" gutterBottom>
        Review the outline
      </Typography>
      <Typography color="text.secondary" sx={{ mb: 2 }}>
        Edit, add, remove or reorder sections, then approve the outline to start the research.
      </Typography>
      {approval.isError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {errorMessage(approval.error)}
          {resetAt && ` Try again after ${formatResetTime(resetAt)}.`}
        </Alert>
      )}
      <OutlineEditor
        outline={outline}
        disabled={approval.isLoading || approval.isSuccess}
        onApprove={(approved) => void approveOutline({ reportId, outline: approved })}
      />
    </Paper>
  );
}

/**
 * A research report: its live progress and, once planned, the outline to approve; then the
 * sections in outline order, the cited sources, its analysis, then chat
 * about it. While it waits for feedback, each section takes a change request, the whole report
 * takes one, and it can be finalized.
 */
export function Report() {
  const { reportId = "" } = useParams();
  const [polling, setPolling] = useState(false);
  // The last status the progress stream reported, for the report it belongs to (RP-62).
  const [live, setLive] = useState<{ reportId: string; status: ReportStatus } | null>(null);
  const onLiveStatus = useCallback(
    (status: ReportStatus) =>
      setLive((prev) =>
        prev?.reportId === reportId && prev.status === status ? prev : { reportId, status },
      ),
    [reportId],
  );
  // A feedback or finalize request the server accepted. The report can stay `awaiting_feedback`
  // until the worker picks the job up, so the page stays locked and refreshing until then.
  const [accepted, setAccepted] = useState<{
    reportId: string;
    kind: "feedback" | "finalize";
    updatedAt: string;
  } | null>(null);
  // currentData, not data: while another report loads, don't show the previous one.
  const { currentData: report, error, isLoading, isFetching } = useGetReportQuery(reportId, {
    skip: !reportId,
    pollingInterval: polling ? ACTIVE_POLL_MS : 0,
  });

  // Still waiting on the accepted request: the report hasn't moved on yet. Feedback counts as
  // picked up once the report changes; finalize only once it leaves `awaiting_feedback`.
  const waitingFor =
    report !== undefined &&
    accepted?.reportId === report.id &&
    report.status === "awaiting_feedback" &&
    (accepted.kind === "finalize" || report.updated_at === accepted.updatedAt)
      ? accepted.kind
      : null;
  // Step-by-step progress comes over SSE (the timeline, RP-26); the page itself refreshes while
  // the worker is busy, so it shows the outline, the sections or the failure once they're ready.
  // It also refreshes while the stream reports a status the page doesn't have yet: after Retry
  // the API still says `failed` until the worker picks the job up, and `failed` isn't active.
  const behindStream =
    report !== undefined && live?.reportId === report.id && live.status !== report.status;
  const shouldPoll =
    (report !== undefined && isActive(report.status)) || waitingFor !== null || behindStream;
  if (shouldPoll !== polling) setPolling(shouldPoll);

  const sourcesByLabel = useMemo(
    () => new Map((report?.sources ?? []).map((source) => [source.label, source])),
    [report],
  );
  const sections = useMemo(
    () => [...(report?.sections ?? [])].sort((a, b) => a.position - b.position),
    [report],
  );
  const revisingIds = useMemo(
    () => (report ? revisingSectionIds(report) : new Set<string>()),
    [report],
  );

  if (!report && (isLoading || isFetching)) return <CircularProgress aria-label="Loading report" />;
  if (!report) {
    const notFound = !reportId || (error && "status" in error && error.status === 404);
    const message = notFound ? "Report not found." : "Could not load the report.";
    return <Alert severity="error">{message}</Alert>;
  }

  // Feedback is open while the report waits for it, and shown (locked) while a revision runs.
  const reviewing = report.status === "awaiting_feedback" || report.status === "revising";
  const locked = report.status !== "awaiting_feedback" || waitingFor !== null;
  // Sections are written and not being changed: analysis and chat can read them.
  const settled = report.status === "awaiting_feedback" || report.status === "done";
  const accept = (kind: "feedback" | "finalize") => () =>
    setAccepted({ reportId: report.id, kind, updatedAt: report.updated_at });
  let reviewStatus = "Request a change to one section or to the whole report, or finalize it.";
  if (waitingFor === "finalize") reviewStatus = "Finalizing the report…";
  else if (waitingFor === "feedback") reviewStatus = "Feedback sent. Starting the revision…";
  else if (report.status === "revising")
    reviewStatus =
      revisingIds.size === 0
        ? "Working out which sections your feedback affects…"
        : `Revising ${revisingIds.size} ${revisingIds.size === 1 ? "section" : "sections"}…`;

  return (
    <>
      <Typography variant="h4" component="h1" gutterBottom>
        {report.topic}
      </Typography>
      {RUN_STATUSES.has(report.status) && (
        <Paper variant="outlined" sx={{ p: 2, mb: 4 }}>
          {/* Keyed by report: a fresh event stream and Retry state per report. */}
          <ProgressTimeline
            key={`progress-${report.id}`}
            reportId={report.id}
            onStatus={onLiveStatus}
          />
        </Paper>
      )}
      {report.status === "awaiting_outline" && report.outline && (
        // Keyed by the report's version: a re-planned outline replaces any edits in progress.
        <OutlineReview
          key={`outline-${report.id}-${report.updated_at}`}
          reportId={report.id}
          outline={report.outline}
        />
      )}
      {report.status === "done" && (
        <Alert severity="success" sx={{ mb: 3 }}>
          This report is finalized.
        </Alert>
      )}
      {reviewing && (
        <Paper
          // A fresh box per report, so a draft or an error never carries over to another one.
          key={report.id}
          variant="outlined"
          component="section"
          aria-label="Feedback"
          sx={{ p: 2, mb: 4 }}
        >
          <Stack
            direction="row"
            spacing={2}
            useFlexGap
            sx={{ alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", mb: 2 }}
          >
            <Typography role="status">{reviewStatus}</Typography>
            <FinalizeButton
              reportId={report.id}
              disabled={locked}
              onFinalized={accept("finalize")}
            />
          </Stack>
          <FeedbackBox
            reportId={report.id}
            clarification={locked ? null : report.clarification}
            disabled={locked}
            onSent={accept("feedback")}
          />
        </Paper>
      )}
      {sections.map((section) => (
        <SectionView
          key={section.id}
          reportId={report.id}
          section={section}
          sourcesByLabel={sourcesByLabel}
          requestChange={reviewing ? (locked ? "disabled" : "enabled") : "hidden"}
          revising={revisingIds.has(section.id)}
          onFeedbackSent={accept("feedback")}
        />
      ))}
      {/* Nothing to cite before the first draft. */}
      {sections.length > 0 && <ReferenceList sources={report.sources} />}
      {/* Analysis (RP-38) and chat (RP-43) need the finished sections. */}
      {settled && (
        <AnalysisPanel
          // Fresh state per report, so a pending run never carries over to another one.
          key={`analysis-${report.id}`}
          reportId={report.id}
          reportUpdatedAt={report.updated_at}
          sections={sections}
          sources={report.sources}
        />
      )}
      {settled && <ChatWindow reportId={report.id} />}
    </>
  );
}
