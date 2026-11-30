import { api } from "./baseApi";

// Sentiment analysis and recommendations (RP-38) on top of the analysis API (RP-37).
//
// These types mirror the contract in the plan under T37 ("Updated during RP-37"). Switch to the
// generated types in ./types once the analysis endpoints are on main (`npm run gen:api`).
//
// - `POST /api/reports/{id}/analysis` → 202, no body: the job runs on the worker and reports on
//   the report's event stream (`analysis {status: done, analysis_id | status: failed, message}`).
//   409 wrong state, nothing finished to analyse, or a run already queued or running (another
//   tab); its `error` is shown as is. 429 `{error, request_id, reset_at}` on quota, 404 unknown
//   report, 503 queue down. GET doesn't say whether a run is going, so the panel locks Run itself.
// - `GET /api/reports/{id}/analysis` → the latest analysis plus `stale`, or null if none.

export type Sentiment = "positive" | "neutral" | "negative";

export interface SectionSentiment {
  /** A section id of `GET /api/reports/{id}`; matched ignoring dashes and case. */
  section_id: string;
  sentiment: Sentiment;
  rationale: string;
}

export interface SourceSentiment {
  /** Stable source label, `S1..Sn`. */
  label: string;
  sentiment: Sentiment;
  rationale: string;
}

export interface OverallSentiment {
  sentiment: Sentiment;
  justification: string;
}

/** One recommendation, traceable to the sections and sources it is drawn from. */
export interface RecommendationItem {
  text: string;
  section_ids: string[];
  source_labels: string[];
}

export interface Recommendations {
  takeaways: RecommendationItem[];
  opportunities: RecommendationItem[];
  risks: RecommendationItem[];
  next_steps: RecommendationItem[];
}

/** A part the analysis couldn't produce: `section:<id>`, `source:<label>`, `overall` or `recommendations`. */
export interface MissingPart {
  part: string;
  reason: string;
}

/**
 * `GET /api/reports/{id}/analysis`. A part that failed is absent (or null) and listed in
 * `missing`. A stale analysis may refer to sections or sources the report no longer has.
 */
export interface Analysis {
  id: string;
  created_at: string;
  /** The report changed since this analysis ran (its `report_hash` no longer matches). */
  stale: boolean;
  sections: SectionSentiment[];
  sources: SourceSentiment[];
  overall: OverallSentiment | null;
  recommendations: Recommendations;
  missing: MissingPart[];
  /** Recommendation items the graph dropped for an unknown ref. */
  dropped_items: number;
}

const analysisApi = api.injectEndpoints({
  endpoints: (build) => ({
    // Refetched by the panel when a job reports and when the report changes.
    getAnalysis: build.query<Analysis | null, string>({
      query: (reportId) => `/reports/${encodeURIComponent(reportId)}/analysis`,
    }),
    // Queues the job. The page waits for its `analysis` event, then refetches `getAnalysis`.
    runAnalysis: build.mutation<unknown, string>({
      query: (reportId) => ({
        url: `/reports/${encodeURIComponent(reportId)}/analysis`,
        method: "POST",
      }),
    }),
  }),
});

export const { useGetAnalysisQuery, useRunAnalysisMutation } = analysisApi;
