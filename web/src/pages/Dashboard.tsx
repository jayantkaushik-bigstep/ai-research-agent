import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Dialog from "@mui/material/Dialog";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogContentText from "@mui/material/DialogContentText";
import DialogTitle from "@mui/material/DialogTitle";
import Link from "@mui/material/Link";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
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
import { NewReportForm } from "../components/NewReportForm";
import { StatusChip } from "../components/StatusChip";

/** How often the list refreshes while a report is still being worked on. */
function formatCreated(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

/** The app's home page: start a report, see every report with its status, delete one. */
export function Dashboard() {
  const [polling, setPolling] = useState(false);
  const { data: reports, isLoading, error, refetch } = useListReportsQuery(undefined, {
    pollingInterval: polling ? ACTIVE_POLL_MS : 0,
  });
  const shouldPoll = (reports ?? []).some((r) => isActive(r.status));
  if (shouldPoll !== polling) setPolling(shouldPoll);

  const [pendingDelete, setPendingDelete] = useState<ReportSummary | null>(null);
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
    <Stack spacing={4}>
      <Typography variant="h4" component="h1">
        Reports
      </Typography>

      <Paper sx={{ p: 3 }}>
        <NewReportForm />
      </Paper>

      {isLoading ? (
        <CircularProgress aria-label="Loading reports" />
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
        <Typography color="text.secondary">
          No reports yet. Enter a topic above to start one.
        </Typography>
      ) : (
        <Paper>
          <Table aria-label="Reports">
            <TableHead>
              <TableRow>
                <TableCell>Topic</TableCell>
                <TableCell>Status</TableCell>
                <TableCell>Created</TableCell>
                <TableCell align="right" aria-label="Actions" />
              </TableRow>
            </TableHead>
            <TableBody>
              {reports.map((report) => (
                <TableRow key={report.id}>
                  <TableCell>
                    <Link component={RouterLink} to={`/reports/${encodeURIComponent(report.id)}`}>
                      {report.topic}
                    </Link>
                  </TableCell>
                  <TableCell>
                    <StatusChip status={report.status} />
                  </TableCell>
                  <TableCell>{formatCreated(report.created_at)}</TableCell>
                  <TableCell align="right">
                    <Button
                      color="error"
                      size="small"
                      onClick={() => {
                        deleteState.reset();
                        setPendingDelete(report);
                      }}
                      aria-label={`Delete report: ${report.topic}`}
                    >
                      Delete
                    </Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Paper>
      )}

      <Dialog
        open={pendingDelete !== null}
        onClose={() => !deleteState.isLoading && setPendingDelete(null)}
        aria-labelledby="delete-report-title"
      >
        <DialogTitle id="delete-report-title">Delete this report?</DialogTitle>
        <DialogContent>
          <DialogContentText>
            "{pendingDelete?.topic}" and its sources, analysis and chats will be deleted. This
            can't be undone.
          </DialogContentText>
          {deleteState.error && (
            <Alert severity="error" sx={{ mt: 2 }}>
              {errorMessage(deleteState.error)}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setPendingDelete(null)} disabled={deleteState.isLoading}>
            Cancel
          </Button>
          <Button color="error" onClick={confirmDelete} disabled={deleteState.isLoading}>
            {deleteState.isLoading ? "Deleting…" : "Delete"}
          </Button>
        </DialogActions>
      </Dialog>
    </Stack>
  );
}
