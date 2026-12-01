import { api } from "./baseApi";

// Report list, creation, deletion and the daily quota (RP-25), one report's view (RP-28),
// outline approval (RP-59), and feedback and finalize (RP-29).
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

/** How often a page refreshes a report (or the list) while the worker is busy with it. */
export const ACTIVE_POLL_MS = 5000;

export function isActive(status: ReportStatus): boolean {
  return ACTIVE_STATUSES.has(status);
}

// Report view (RP-28): one report with its sections, claims and sources, and section history.
// Mirrors the plan's data layer and backend/app/db/models.py; RP-21 must return these shapes.

export type SectionStatus = "pending" | "drafting" | "ready" | "weak" | "insufficient_sources";

export type ClaimVerdict = "supported" | "partial" | "unsupported" | "unverified";

/** A cited source. Only `fetched_ok` sources get a label, so the API returns labelled ones only. */
export interface ReportSource {
  id: string;
  /** Stable global label `S1..Sn`; `[n]` in section markdown refers to `S{n}`. */
  label: string;
  url: string;
  domain: string;
  title: string | null;
}

export interface ReportClaim {
  id: string;
  sentence: string;
  /** Label of the cited source (the API maps `claims.source_id` to it). */
  source_label: string;
  verdict: ClaimVerdict;
  note: string | null;
}

export interface ReportSection {
  id: string;
  position: number;
  title: string;
  /** Markdown with `[n]` citation markers. Untrusted LLM output: rendered without raw HTML. */
  content: string;
  version: number;
  status: SectionStatus;
  /**
   * Labels of the sources this section cites (from `section_sources`). Only these `[n]`
   * markers link to a source; any other number in the text renders as an unknown citation.
   */
  source_labels: string[];
  /** Claims of the current section version. */
  claims: ReportClaim[];
}

/**
 * One section of the planned outline (`OutlineSection` in backend/app/schemas/reports.py). Keep
 * a planned section's `id` when sending it back; an added section gets a fresh one.
 */
export interface OutlineSection {
  id: string;
  title: string;
  subtopics: string[];
  queries: string[];
}

/** The planned outline, and the body of `POST /api/reports/{id}/outline` (in report order). */
export interface Outline {
  sections: OutlineSection[];
}

/** `GET /api/reports/{id}` */
export interface ReportDetail extends ReportSummary {
  /** The outline waiting for approval while the report is `awaiting_outline`; null otherwise. */
  outline: Outline | null;
  /** Whether the report is in the chat knowledge base (`reports.kb_ingested`, RP-43). */
  kb_ingested: boolean;
  sections: ReportSection[];
  sources: ReportSource[];
  /**
   * The feedback router's question when it couldn't tell what a request meant
   * (`needs_clarification`, T16), while the report is `awaiting_feedback`; null otherwise.
   * Plain text, shown as text.
   */
  clarification: string | null;
}

/** One item of `GET /api/reports/{id}/sections/{sid}/versions`, oldest first. */
export interface SectionVersion {
  version: number;
  content: string;
  change_request: string | null;
  created_at: string;
}

// Feedback (RP-29). `POST /api/reports/{id}/feedback` takes a change request for one section
// (`section_id` set: the router's classifier is skipped) or for the whole report (the router
// picks the target sections, or asks a clarification question). Both it and
// `POST …/finalize` are accepted with a 2xx whose body isn't used: the report is refetched.

export const FEEDBACK_MAX_CHARS = 2000;

export interface FeedbackRequest {
  message: string;
  /** Omitted for feedback on the whole report. */
  section_id?: string;
}

/**
 * Sections being rewritten right now. While the report is `revising`, the targeted sections are
 * `drafting` (or `pending`, for a section the request adds); every other section is untouched
 * (Contract 2), so it doesn't show as updating.
 */
export function revisingSectionIds(report: ReportDetail): Set<string> {
  if (report.status !== "revising") return new Set();
  return new Set(
    report.sections
      .filter((section) => section.status === "drafting" || section.status === "pending")
      .map((section) => section.id),
  );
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
    getReport: build.query<ReportDetail, string>({
      query: (id) => `/reports/${encodeURIComponent(id)}`,
      providesTags: (_result, _error, id) => [{ type: "Report", id }],
    }),
    // Tagged with the report, so anything that invalidates the report refreshes its history too.
    getSectionVersions: build.query<SectionVersion[], { reportId: string; sectionId: string }>({
      query: ({ reportId, sectionId }) =>
        `/reports/${encodeURIComponent(reportId)}` +
        `/sections/${encodeURIComponent(sectionId)}/versions`,
      providesTags: (_result, _error, { reportId }) => [{ type: "Report", id: reportId }],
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
    // Approves the planned outline, as edited (RP-59). The API sets the report `researching` in
    // the same transaction as its state guard, so the refetch already shows research started.
    approveOutline: build.mutation<unknown, { reportId: string; outline: Outline }>({
      query: ({ reportId, outline }) => ({
        url: `/reports/${encodeURIComponent(reportId)}/outline`,
        method: "POST",
        body: outline,
      }),
      invalidatesTags: (_result, _error, { reportId }) => [
        { type: "Report", id: "LIST" },
        { type: "Report", id: reportId },
      ],
    }),
    sendFeedback: build.mutation<unknown, FeedbackRequest & { reportId: string }>({
      query: ({ reportId, ...body }) => ({
        url: `/reports/${encodeURIComponent(reportId)}/feedback`,
        method: "POST",
        body,
      }),
      invalidatesTags: (_result, _error, { reportId }) => [{ type: "Report", id: reportId }],
    }),
    finalizeReport: build.mutation<unknown, string>({
      query: (id) => ({ url: `/reports/${encodeURIComponent(id)}/finalize`, method: "POST" }),
      invalidatesTags: (_result, _error, id) => [
        { type: "Report", id: "LIST" },
        { type: "Report", id },
      ],
    }),
  }),
});

export const {
  useListReportsQuery,
  useGetReportQuery,
  useGetSectionVersionsQuery,
  useGetQuotaQuery,
  useCreateReportMutation,
  useDeleteReportMutation,
  useRetryReportMutation,
  useApproveOutlineMutation,
  useSendFeedbackMutation,
  useFinalizeReportMutation,
} = reportsApi;
