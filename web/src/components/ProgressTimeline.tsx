import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Step from "@mui/material/Step";
import StepLabel from "@mui/material/StepLabel";
import Stepper from "@mui/material/Stepper";
import Typography from "@mui/material/Typography";
import { useEffect, useState } from "react";

import { type ReportStatus, useRetryReportMutation } from "../api/reports";
import { useRunEvents, type Connection, type RunState, type Stage } from "../hooks/useRunEvents";

const STEPS: { stage: Stage; label: string }[] = [
  { stage: "planning", label: "Planning" },
  { stage: "researching", label: "Researching" },
  { stage: "verifying", label: "Verifying" },
  { stage: "ready", label: "Ready" },
];

function describe(run: RunState, connection: Connection): string {
  const sections = run.total === null ? "" : ` ${run.completed}/${run.total} sections`;
  let text: string;
  if (run.status === null)
    text = connection === "open" ? "Waiting for the run to start" : "Connecting…";
  else if (run.status === "failed") text = "Run failed";
  else if (run.status === "awaiting_outline") text = "Outline ready for your review";
  else if (run.status === "done") text = "Report finalized";
  else if (run.stage === "ready") text = "Report ready";
  else if (run.stage === "researching") text = `Researching${sections}`;
  else if (run.stage === "verifying") text = `Verifying${sections}`;
  else text = "Planning the outline";
  return connection === "reconnecting" ? `${text} · Reconnecting…` : text;
}

/**
 * Live progress of a report run: planning → researching N/M sections → verifying → ready.
 * `onStatus` hears every status the stream reports, so the page can tell when its copy of the
 * report is behind (RP-62).
 */
export function ProgressTimeline({
  reportId,
  onStatus,
}: {
  reportId: string;
  onStatus?: (status: ReportStatus) => void;
}) {
  const { run, connection } = useRunEvents(reportId);
  useEffect(() => {
    if (run.status !== null) onStatus?.(run.status);
  }, [run.status, onStatus]);
  const [retryReport, retry] = useRetryReportMutation();
  // The event id when Retry was clicked. The outcome (accepted, or refused) belongs to that
  // moment of the run: once a newer event arrives, the button and warning reset.
  const [retriedAt, setRetriedAt] = useState<number | null>(null);

  const failed = run.status === "failed";
  const stepIndex = STEPS.findIndex((step) => step.stage === run.stage);
  const activeStep = run.stage === "ready" && !failed ? STEPS.length : stepIndex;
  const retryIsCurrent = retriedAt === run.lastEventId;
  const waitingForRetry = retry.isSuccess && retryIsCurrent;
  const retryRefused = retry.isError && retryIsCurrent;

  const onRetry = () => {
    setRetriedAt(run.lastEventId);
    void retryReport(reportId);
  };

  return (
    <Box component="section" aria-label="Report progress">
      <Stepper activeStep={activeStep} alternativeLabel>
        {STEPS.map((step, index) => (
          <Step key={step.stage}>
            <StepLabel error={failed && index === stepIndex}>{step.label}</StepLabel>
          </Step>
        ))}
      </Stepper>
      <Typography role="status" align="center" sx={{ mt: 2 }}>
        {describe(run, connection)}
      </Typography>
      {failed && (
        <Alert
          severity="error"
          sx={{ mt: 2 }}
          action={
            <Button
              color="inherit"
              size="small"
              onClick={onRetry}
              disabled={retry.isLoading || waitingForRetry}
            >
              {retry.isLoading || waitingForRetry ? "Retrying…" : "Retry"}
            </Button>
          }
        >
          {run.error ?? "The run stopped with an error."}
        </Alert>
      )}
      {failed && retryRefused && (
        <Alert severity="warning" sx={{ mt: 1 }}>
          Retry didn't go through. Try again in a moment.
        </Alert>
      )}
    </Box>
  );
}
