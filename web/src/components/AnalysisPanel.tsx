import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Typography from "@mui/material/Typography";
import { useEffect, useMemo, useRef, useState } from "react";

import { useGetAnalysisQuery, useRunAnalysisMutation, type Analysis } from "../api/analysis";
import { errorMessage, formatResetTime, quotaResetAt } from "../api/errors";
import type { ReportSection, ReportSource } from "../api/reports";
import { useRunEvents } from "../hooks/useRunEvents";
import { buildRefs, sectionKey, sourceMarker, type ReportRefs } from "./reportRefs";
import { Recommendations } from "./Recommendations";
import { SentimentPanel } from "./SentimentPanel";

/**
 * How long the page waits for the job's `analysis` event before saying it is taking longer, in
 * case the event never comes (the worker or the stream is down).
 */
export const ANALYSIS_WAIT_MS = 3 * 60_000;

/** The parts the analysis couldn't produce, as the user should read them. */
function missingParts(analysis: Analysis, refs: ReportRefs): string[] {
  return analysis.missing.flatMap(({ part }) => {
    if (part === "overall") return ["the overall sentiment"];
    if (part === "recommendations") return ["the recommendations"];
    if (part.startsWith("section:")) {
      const section = refs.sections.get(sectionKey(part.slice("section:".length)));
      return section ? [`the "${section.title}" section`] : [];
    }
    if (part.startsWith("source:")) {
      const label = part.slice("source:".length);
      return refs.sources.has(label) ? [`source ${sourceMarker(label)}`] : [];
    }
    return [];
  });
}

/**
 * Sentiment and recommendations for a report (RP-38): runs the analysis, waits for the job's
 * `analysis` event on the report's stream, shows the latest result and says when the report has
 * changed since.
 */
export function AnalysisPanel({
  reportId,
  reportUpdatedAt,
  sections,
  sources,
}: {
  reportId: string;
  /** The report's `updated_at`: when it changes, `stale` is read again. */
  reportUpdatedAt: string;
  /** The report's sections, in outline order. */
  sections: ReportSection[];
  sources: ReportSource[];
}) {
  // A run the server accepted, until an `analysis` event after `since` (the last event seen when
  // Run was clicked) reports it. GET doesn't say a run is going, so this is what locks Run.
  // After ANALYSIS_WAIT_MS it turns `late`: Run unlocks, but a later outcome still shows.
  const [pending, setPending] = useState<{
    since: number | null;
    previousId: string | null;
    late: boolean;
  } | null>(null);
  const [jobError, setJobError] = useState<string | null>(null);
  const {
    currentData: analysis,
    error: loadError,
    isLoading,
    refetch,
  } = useGetAnalysisQuery(reportId, { refetchOnMountOrArgChange: true });
  const [runAnalysis, { isLoading: starting, error: runError }] = useRunAnalysisMutation();
  // The stream stays open after the report is done: an analysis of a finished report reports there.
  const { run: events } = useRunEvents(reportId, { closeWhenDone: false });
  const outcome = events.analysis;

  // Our job's outcome: newer than the click, and (if done) not the analysis already shown. A
  // replayed event can only pass if Run was clicked before the replay finished.
  if (
    pending &&
    outcome &&
    (pending.since === null || outcome.eventId > pending.since) &&
    !(outcome.status === "done" && outcome.analysisId === pending.previousId)
  ) {
    setPending(null);
    setJobError(outcome.status === "failed" ? outcome.message : null);
  }

  // A finished job (ours, or one started elsewhere) made a new analysis: read it.
  const doneId = outcome?.status === "done" ? outcome.analysisId : null;
  const shownId = analysis?.id ?? null;
  useEffect(() => {
    if (doneId !== null && doneId !== shownId) refetch();
  }, [doneId, shownId, refetch]);

  const waiting = pending !== null && !pending.late;
  useEffect(() => {
    if (!waiting) return;
    const timer = setTimeout(() => {
      setPending((current) => current && { ...current, late: true });
      refetch();
    }, ANALYSIS_WAIT_MS);
    return () => clearTimeout(timer);
  }, [waiting, refetch]);

  // A revision changes the report, which may make the analysis stale.
  const seenUpdatedAt = useRef(reportUpdatedAt);
  useEffect(() => {
    if (seenUpdatedAt.current === reportUpdatedAt) return;
    seenUpdatedAt.current = reportUpdatedAt;
    refetch();
  }, [reportUpdatedAt, refetch]);

  const refs = useMemo(() => buildRefs(sections, sources), [sections, sources]);

  const run = () => {
    setJobError(null);
    const since = events.lastEventId;
    const previousId = analysis?.id ?? null;
    runAnalysis(reportId)
      .unwrap()
      .then(() => setPending({ since, previousId, late: false }))
      // Shown from the mutation's error state.
      .catch(() => {});
  };
  const busy = starting || waiting;
  // Run waits for the stream's first (replayed) event, so `since` marks where the history ends
  // and an old outcome replayed after the click can't pass for this run's.
  const canRun = !busy && !isLoading && events.lastEventId !== null;
  const resetAt = quotaResetAt(runError);
  const missing = analysis ? missingParts(analysis, refs) : [];

  return (
    <Box component="section" aria-labelledby="analysis-heading" sx={{ mt: 4 }}>
      <Box
        sx={{ display: "flex", alignItems: "center", gap: 2, flexWrap: "wrap", mb: 1 }}
      >
        <Typography id="analysis-heading" variant="h5" component="h2">
          Analysis
        </Typography>
        <Button
          variant={analysis ? "outlined" : "contained"}
          onClick={run}
          disabled={!canRun}
        >
          {analysis ? "Run again" : "Run analysis"}
        </Button>
      </Box>

      <Box role="status" sx={{ mb: busy || pending?.late ? 2 : 0 }}>
        {busy && (
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <CircularProgress size={16} aria-hidden="true" />
            <Typography variant="body2" color="text.secondary">
              Analysing the report… This usually takes a minute.
            </Typography>
          </Box>
        )}
        {pending?.late && (
          <Typography variant="body2" color="text.secondary">
            The analysis is taking longer than expected. It will show here when it finishes, or
            you can run it again.
          </Typography>
        )}
      </Box>

      {jobError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {jobError}
        </Alert>
      )}
      {runError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {errorMessage(runError)}
          {resetAt && ` You can run another analysis after ${formatResetTime(resetAt)}.`}
        </Alert>
      )}

      {isLoading ? (
        <CircularProgress aria-label="Loading analysis" />
      ) : analysis ? (
        <>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            Analysed {new Date(analysis.created_at).toLocaleString()}. Labels are a model's reading
            of the report, drawn from the sections and sources linked to each item.
          </Typography>
          {analysis.stale && (
            <Alert
              severity="warning"
              sx={{ mb: 2 }}
              action={
                <Button color="inherit" size="small" onClick={run} disabled={!canRun}>
                  Re-run analysis
                </Button>
              }
            >
              The report has changed since this analysis ran, so it may be out of date.
            </Alert>
          )}
          {missing.length > 0 && (
            <Alert severity="info" role="note" sx={{ mb: 2 }}>
              Some parts could not be produced: {missing.join(", ")}.
            </Alert>
          )}
          <SentimentPanel analysis={analysis} sections={sections} refs={refs} />
          <Recommendations recommendations={analysis.recommendations} refs={refs} />
        </>
      ) : analysis === null ? (
        <Typography color="text.secondary">
          No analysis yet. Run one to see the report's sentiment and recommendations, each linked to
          the sections and sources it rests on.
        </Typography>
      ) : (
        loadError && <Alert severity="error">Could not load the analysis.</Alert>
      )}
    </Box>
  );
}
