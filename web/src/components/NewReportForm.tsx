import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router";

import { errorMessage, formatResetTime, quotaResetAt } from "../api/errors";
import {
  TOPIC_MAX_CHARS,
  TOPIC_MIN_CHARS,
  useCreateReportMutation,
  useGetQuotaQuery,
} from "../api/reports";

function topicError(topic: string): string | null {
  const length = topic.trim().length;
  if (length < TOPIC_MIN_CHARS) return `Use at least ${TOPIC_MIN_CHARS} characters.`;
  if (length > TOPIC_MAX_CHARS) return `Use at most ${TOPIC_MAX_CHARS} characters.`;
  return null;
}

/**
 * Topic field, today's remaining quota, and the button that starts a report. Once the report is
 * created, its page opens: that's where its progress and outline are.
 */
export function NewReportForm() {
  const [topic, setTopic] = useState("");
  const [touched, setTouched] = useState(false);
  const { data: quota } = useGetQuotaQuery();
  const [createReport, { isLoading, error, reset }] = useCreateReportMutation();
  const navigate = useNavigate();

  const validation = topicError(topic);
  const showValidation = touched && validation !== null;
  const remaining = quota ? Math.max(0, quota.reports_per_day - quota.reports_used) : null;
  // Either the server refused with a 429, or the quota already shows nothing left.
  const resetAt = quotaResetAt(error) ?? (quota && remaining === 0 ? quota.reset_at : null);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setTouched(true);
    if (validation) return;
    try {
      const report = await createReport({ topic: topic.trim() }).unwrap();
      void navigate(`/reports/${encodeURIComponent(report.id)}`);
    } catch {
      // Shown from the mutation's `error` below.
    }
  }

  return (
    <Box component="form" noValidate onSubmit={onSubmit} aria-label="New report">
      <Stack spacing={2}>
        <TextField
          label="Research topic"
          value={topic}
          onChange={(e) => {
            setTopic(e.target.value);
            if (error) reset();
          }}
          onBlur={() => setTouched(topic.length > 0)}
          error={showValidation}
          helperText={
            showValidation ? validation : `${topic.trim().length}/${TOPIC_MAX_CHARS} characters`
          }
          inputProps={{ maxLength: TOPIC_MAX_CHARS + 50 }}
          fullWidth
        />
        <Stack direction="row" spacing={2} sx={{ alignItems: "center" }}>
          <Button
            type="submit"
            variant="contained"
            disabled={isLoading || remaining === 0}
          >
            {isLoading ? "Starting…" : "Start research"}
          </Button>
          {quota && (
            <Typography variant="body2" color="text.secondary">
              {remaining} of {quota.reports_per_day} reports left today
            </Typography>
          )}
        </Stack>
        {resetAt ? (
          <Alert severity="warning">
            You've used today's report limit. You can start a new report after{" "}
            {formatResetTime(resetAt)}.
          </Alert>
        ) : (
          error && <Alert severity="error">{errorMessage(error)}</Alert>
        )}
      </Stack>
    </Box>
  );
}
