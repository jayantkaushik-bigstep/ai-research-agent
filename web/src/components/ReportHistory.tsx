import Box from "@mui/material/Box";
import List from "@mui/material/List";
import ListItemButton from "@mui/material/ListItemButton";
import Typography from "@mui/material/Typography";
import { Link as RouterLink, useMatch } from "react-router";

import { useListReportsQuery, type ReportStatus } from "../api/reports";
import { ACCENT } from "../app/theme";

const DOT_COLOR: Partial<Record<ReportStatus, string>> = {
  done: ACCENT,
  failed: "#D9534F",
  awaiting_outline: "#E0A030",
  awaiting_feedback: "#E0A030",
};

/** Past reports, newest first, as sidebar links. The open report is highlighted. */
export function ReportHistory({ onNavigate }: { onNavigate?: () => void }) {
  const { data: reports, isLoading, error } = useListReportsQuery();
  const open = useMatch("/reports/:reportId")?.params.reportId;

  if (isLoading) return null;
  if (error) {
    return (
      <Typography variant="body2" color="text.secondary" sx={{ px: 1.5 }}>
        Couldn't load your reports.
      </Typography>
    );
  }
  if (!reports?.length) {
    return (
      <Typography variant="body2" color="text.secondary" sx={{ px: 1.5 }}>
        Your research will show up here.
      </Typography>
    );
  }

  return (
    <List dense disablePadding aria-label="Report history">
      {reports.map((report) => (
        <ListItemButton
          key={report.id}
          component={RouterLink}
          to={`/reports/${encodeURIComponent(report.id)}`}
          selected={report.id === open}
          onClick={onNavigate}
          title={report.topic}
          sx={{ borderRadius: 2.5, gap: 1.25, py: 0.9 }}
        >
          <Box
            aria-hidden="true"
            sx={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              flexShrink: 0,
              bgcolor: DOT_COLOR[report.status] ?? "text.disabled",
            }}
          />
          <Typography noWrap sx={{ fontSize: 14 }}>
            {report.topic}
          </Typography>
        </ListItemButton>
      ))}
    </List>
  );
}
