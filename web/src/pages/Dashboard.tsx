import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogContentText from "@mui/material/DialogContentText";
import DialogTitle from "@mui/material/DialogTitle";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import List from "@mui/material/List";
import ListItem from "@mui/material/ListItem";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { useState } from "react";
import { Link as RouterLink } from "react-router";

import { errorMessage } from "../api/errors";
import {
  ACTIVE_POLL_MS,
  isActive,
  useDeleteReportMutation,
  useListReportsQuery,
  type ReportSummary,
} from "../api/reports";
import { TrashIcon } from "../components/icons";
import { NewReportForm } from "../components/NewReportForm";
import { StatusChip } from "../components/StatusChip";

/** How often the list refreshes while a report is still being worked on. */
function formatCreated(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

/** The app's home page: start a report, see every report with its status, delete one. */
export function Dashboard() {
  const [polling, setPolling] = useState(false);
  const {
    data: reports,
    isLoading,
    error,
    refetch,
  } = useListReportsQuery(undefined, {
    pollingInterval: polling ? ACTIVE_POLL_MS : 0,
  });
  const shouldPoll = (reports ?? []).some((r) => isActive(r.status));
  if (shouldPoll !== polling) setPolling(shouldPoll);

  const [pendingDelete, setPendingDelete] = useState<ReportSummary | null>(
    null,
  );
  const [deleteReport, deleteState] = useDeleteReportMutation();

  async function confirmDelete() {
    if (!pendingDelete) return;
    try {
      await deleteReport(pendingDelete.id).unwrap();
      setPendingDelete(null);
    } catch {
      // Shown inside the dialog from `deleteState.error`.
    }
  }

  return (
    <Stack spacing={5} sx={{ maxWidth: 760, mx: "auto" }}>
      <Stack spacing={3} sx={{ pt: { xs: 2, md: 8 } }}>
        <Typography
          variant="h4"
          component="h1"
          sx={{ textAlign: "center", fontSize: { xs: 26, md: 32 } }}
        >
          What would you like to research?
        </Typography>
        <NewReportForm />
      </Stack>

      {isLoading ? (
        <CircularProgress
          aria-label="Loading reports"
          sx={{ alignSelf: "center" }}
        />
      ) : error ? (
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => refetch()}>
              Try again
            </Button>
          }
        >
          {errorMessage(error)}
        </Alert>
      ) : !reports?.length ? (
        <Typography color="text.secondary" sx={{ textAlign: "center" }}>
          No reports yet. Enter a topic above to start one.
        </Typography>
      ) : (
        <Stack spacing={1}>
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ fontWeight: 600 }}
          >
            Your reports
          </Typography>
          <List aria-label="Reports" disablePadding>
            {reports.map((report) => (
              <ListItem
                key={report.id}
                disableGutters
                sx={{
                  gap: 2,
                  px: 2,
                  py: 1.25,
                  borderRadius: 3,
                  "&:hover": { bgcolor: "action.hover" },
                  "&:hover .delete-report, & .delete-report:focus-visible": {
                    opacity: 1,
                  },
                }}
              >
                <Stack sx={{ flex: 1, minWidth: 0 }}>
                  <Link
                    component={RouterLink}
                    to={`/reports/${encodeURIComponent(report.id)}`}
                    noWrap
                    sx={{ fontWeight: 500 }}
                  >
                    {report.topic}
                  </Link>
                  <Typography variant="caption" color="text.secondary">
                    {formatCreated(report.created_at)}
                  </Typography>
                </Stack>
                <StatusChip status={report.status} />
                <IconButton
                  className="delete-report"
                  size="small"
                  color="error"
                  onClick={() => {
                    deleteState.reset();
                    setPendingDelete(report);
                  }}
                  aria-label={`Delete report: ${report.topic}`}
                  sx={{
                    opacity: { xs: 1, md: 0 },
                    transition: "opacity 120ms",
                  }}
                >
                  <TrashIcon fontSize="small" />
                </IconButton>
              </ListItem>
            ))}
          </List>
        </Stack>
      )}

      <Dialog
        open={pendingDelete !== null}
        onClose={() => !deleteState.isLoading && setPendingDelete(null)}
        aria-labelledby="delete-report-title"
      >
        <DialogTitle id="delete-report-title">Delete this report?</DialogTitle>
        <DialogContent>
          <DialogContentText>
            "{pendingDelete?.topic}" and its sources, analysis and chats will be
            deleted. This can't be undone.
          </DialogContentText>
          {deleteState.error && (
            <Alert severity="error" sx={{ mt: 2 }}>
              {errorMessage(deleteState.error)}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button
            onClick={() => setPendingDelete(null)}
            disabled={deleteState.isLoading}
          >
            Cancel
          </Button>
          <Button
            color="error"
            onClick={confirmDelete}
            disabled={deleteState.isLoading}
          >
            {deleteState.isLoading ? "Deleting…" : "Delete"}
          </Button>
        </DialogActions>
      </Dialog>
    </Stack>
  );
}
