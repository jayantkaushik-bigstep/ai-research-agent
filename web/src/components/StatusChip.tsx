import Chip, { type ChipProps } from "@mui/material/Chip";

import type { ReportStatus } from "../api/reports";

const STATUS: Record<ReportStatus, { label: string; color: ChipProps["color"] }> = {
  queued: { label: "Queued", color: "default" },
  planning: { label: "Planning", color: "info" },
  awaiting_outline: { label: "Outline ready", color: "warning" },
  researching: { label: "Researching", color: "info" },
  awaiting_feedback: { label: "Ready for review", color: "warning" },
  revising: { label: "Revising", color: "info" },
  done: { label: "Done", color: "success" },
  failed: { label: "Failed", color: "error" },
};

export function StatusChip({ status }: { status: ReportStatus }) {
  // An unknown status from a newer backend still renders, just without a colour.
  const { label, color } = STATUS[status] ?? { label: status, color: "default" };
  return <Chip size="small" label={label} color={color} variant="outlined" />;
}
