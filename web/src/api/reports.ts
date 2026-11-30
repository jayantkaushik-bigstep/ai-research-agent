import { api } from "./baseApi";

// Report list, creation, deletion and the daily quota (RP-25).
//
// These types mirror what the reports API (RP-21) and quotas (RP-18) will return; the status
// values match `ReportStatus` in backend/app/db/models.py. Switch to the generated types in
// ./types once those endpoints exist (`npm run gen:api`).

export type ReportStatus =
  | "queued"
  | "planning"
  | "awaiting_outline"
  | "researching"
  | "awaiting_feedback"
  | "revising"
  | "done"
  | "failed";

export interface ReportSummary {
  id: string;
  topic: string;
  status: ReportStatus;
  created_at: string;
  updated_at: string;
}

export interface Quota {
  reports_used: number;
  reports_per_day: number;
  /** When today's counters reset (start of the next UTC day), ISO 8601. */
  reset_at: string;
}

/**
 * The body of a 429 from any quota-checked endpoint: `QuotaErrorBody` in
 * backend/app/schemas/system.py (RP-18). `reset_at` is null for caps that never reset, such as
 * feedback rounds per report.
 */
export interface QuotaExceededBody {
  error: string;
  request_id: string | null;
  reset_at: string | null;
}

export const TOPIC_MIN_CHARS = 5;
export const TOPIC_MAX_CHARS = 200;

/** Statuses where the worker is still busy, so the list keeps refreshing. */
const ACTIVE_STATUSES: ReadonlySet<ReportStatus> = new Set([
  "queued",
  "planning",
  "researching",
  "revising",
]);

export function isActive(status: ReportStatus): boolean {
  return ACTIVE_STATUSES.has(status);
}

const reportsApi = api.enhanceEndpoints({ addTagTypes: ["Report", "Quota"] }).injectEndpoints({
  endpoints: (build) => ({
    listReports: build.query<ReportSummary[], void>({
      query: () => "/reports",
      providesTags: (reports = []) => [
        { type: "Report", id: "LIST" },
        ...reports.map((r) => ({ type: "Report" as const, id: r.id })),
      ],
    }),
    getQuota: build.query<Quota, void>({
      query: () => "/quota",
      providesTags: ["Quota"],
    }),
    createReport: build.mutation<ReportSummary, { topic: string }>({
      query: (body) => ({ url: "/reports", method: "POST", body }),
      invalidatesTags: [{ type: "Report", id: "LIST" }, "Quota"],
    }),
    deleteReport: build.mutation<void, string>({
      query: (id) => ({ url: `/reports/${encodeURIComponent(id)}`, method: "DELETE" }),
      invalidatesTags: (_result, _error, id) => [
        { type: "Report", id: "LIST" },
        { type: "Report", id },
      ],
    }),
    // Resumes a failed run from its last checkpoint (RP-26). The body isn't used: progress
    // arrives over the report's event stream.
    retryReport: build.mutation<unknown, string>({
      query: (id) => ({ url: `/reports/${encodeURIComponent(id)}/retry`, method: "POST" }),
      invalidatesTags: (_result, _error, id) => [{ type: "Report", id }],
    }),
  }),
});

export const {
  useListReportsQuery,
  useGetQuotaQuery,
  useCreateReportMutation,
  useDeleteReportMutation,
  useRetryReportMutation,
} = reportsApi;
