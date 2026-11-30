import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogContentText from "@mui/material/DialogContentText";
import DialogTitle from "@mui/material/DialogTitle";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import type { SerializedError } from "@reduxjs/toolkit";
import type { FetchBaseQueryError } from "@reduxjs/toolkit/query";
import { useId, useState, type FormEvent } from "react";

import { errorMessage, formatResetTime } from "../api/errors";
import {
  FEEDBACK_MAX_CHARS,
  type QuotaExceededBody,
  useFinalizeReportMutation,
  useSendFeedbackMutation,
} from "../api/reports";

type ApiError = FetchBaseQueryError | SerializedError;

/** What a refused feedback request tells the user. */
function FeedbackError({ error }: { error: ApiError }) {
  if ("status" in error && error.status === 429) {
    // The feedback cap is per report and never resets (reset_at null); say when, if it does.
    const resetAt = (error.data as Partial<QuotaExceededBody> | undefined)?.reset_at;
    const next =
      typeof resetAt === "string"
        ? `You can send more after ${formatResetTime(resetAt)}.`
        : "You can still finalize the report.";
    return (
      <Alert severity="warning" sx={{ mt: 1 }}>
        {errorMessage(error).replace(/\.?$/, ".")} {next}
      </Alert>
    );
  }
  if ("status" in error && error.status === 409) {
    return (
      <Alert severity="error" sx={{ mt: 1 }}>
        The report is busy with another change. Try again once it's done.
      </Alert>
    );
  }
  return (
    <Alert severity="error" sx={{ mt: 1 }}>
      {errorMessage(error)}
    </Alert>
  );
}

/**
 * A change request for one section (`section` set: sent with its `section_id`, so only that
 * section is rewritten) or for the whole report. When the feedback router asked a clarification
 * question, it is shown above the field and the next request answers it.
 */
export function FeedbackBox({
  reportId,
  section,
  clarification = null,
  disabled = false,
  onSent,
  onCancel,
}: {
  reportId: string;
  section?: { id: string; title: string };
  /** The router's question (server text, rendered as plain text). */
  clarification?: string | null;
  /** True while the report can't take feedback (revising, finalizing). */
  disabled?: boolean;
  /** Called once the server accepted the request. */
  onSent?: () => void;
  /** Shows a Cancel button. */
  onCancel?: () => void;
}) {
  const [message, setMessage] = useState("");
  const [sendFeedback, { isLoading, error, reset }] = useSendFeedbackMutation();
  const questionId = useId();
  const helperId = useId();

  const trimmed = message.trim();
  const tooLong = trimmed.length > FEEDBACK_MAX_CHARS;
  const canSend = trimmed.length > 0 && !tooLong && !isLoading && !disabled;

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (!canSend) return;
    try {
      await sendFeedback({
        reportId,
        message: trimmed,
        ...(section ? { section_id: section.id } : {}),
      }).unwrap();
      setMessage("");
      onSent?.();
    } catch {
      // Shown from the mutation's `error` below.
    }
  }

  let label = "Feedback on the whole report";
  if (section) label = `Change to ${section.title}`;
  else if (clarification) label = "Your answer";

  return (
    <Box
      component="form"
      noValidate
      onSubmit={onSubmit}
      aria-label={section ? `Request a change to ${section.title}` : "Feedback on the report"}
    >
      {clarification && (
        <Alert severity="info" role="status" id={questionId} sx={{ mb: 2 }}>
          <AlertTitle>Your last request needs more detail</AlertTitle>
          {clarification}
        </Alert>
      )}
      <TextField
        label={label}
        value={message}
        onChange={(e) => {
          setMessage(e.target.value);
          if (error) reset();
        }}
        multiline
        minRows={2}
        fullWidth
        error={tooLong}
        helperText={
          tooLong
            ? `Use at most ${FEEDBACK_MAX_CHARS} characters.`
            : `${trimmed.length}/${FEEDBACK_MAX_CHARS} characters`
        }
        // A section's box opens on request, so the field takes focus; the report's box doesn't.
        autoFocus={section !== undefined}
        // InputBase's own aria-describedby (the helper text) is replaced by inputProps, so name both.
        FormHelperTextProps={{ id: helperId }}
        inputProps={{
          "aria-describedby": clarification ? `${questionId} ${helperId}` : helperId,
        }}
      />
      <Stack direction="row" spacing={1} sx={{ mt: 1 }}>
        <Button type="submit" variant="contained" disabled={!canSend}>
          {isLoading ? "Sending…" : clarification ? "Send answer" : "Send"}
        </Button>
        {onCancel && (
          <Button onClick={onCancel} disabled={isLoading}>
            Cancel
          </Button>
        )}
      </Stack>
      {error && <FeedbackError error={error} />}
    </Box>
  );
}

/** Ends the feedback loop (`POST …/finalize`), after a confirmation: it can't be undone. */
export function FinalizeButton({
  reportId,
  disabled = false,
  onFinalized,
}: {
  reportId: string;
  disabled?: boolean;
  /** Called once the server accepted the request; the report turns `done` when the run ends. */
  onFinalized: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [finalizeReport, { isLoading, error }] = useFinalizeReportMutation();
  const titleId = useId();

  // The dialog stays open (its buttons disabled) until the server answers, so it can't send twice.
  async function onConfirm() {
    try {
      await finalizeReport(reportId).unwrap();
      onFinalized();
    } catch {
      // Shown from the mutation's `error` below.
    }
    setConfirming(false);
  }
  const closeDialog = () => {
    if (!isLoading) setConfirming(false);
  };

  return (
    <Box>
      <Button
        variant="outlined"
        onClick={() => setConfirming(true)}
        disabled={disabled || isLoading}
      >
        {isLoading ? "Finalizing…" : "Finalize report"}
      </Button>
      {error && (
        <Alert severity="error" sx={{ mt: 1 }}>
          {errorMessage(error)}
        </Alert>
      )}
      <Dialog open={confirming} onClose={closeDialog} aria-labelledby={titleId}>
        <DialogTitle id={titleId}>Finalize this report?</DialogTitle>
        <DialogContent>
          <DialogContentText>
            You won't be able to request more changes after this.
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={closeDialog} disabled={isLoading}>
            Cancel
          </Button>
          <Button variant="contained" onClick={onConfirm} disabled={isLoading}>
            {isLoading ? "Finalizing…" : "Finalize"}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
