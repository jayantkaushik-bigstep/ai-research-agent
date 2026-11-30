import { http, HttpResponse } from "msw";

import type { Analysis } from "../api/analysis";
import { sampleReport } from "./reports";

/** Synthetic analysis of the sample report, for the MSW mocks and tests (analysis API, RP-37). */
export const sampleAnalysis: Analysis = {
  id: "an-1",
  created_at: "2026-11-30T09:30:00Z",
  stale: false,
  sections: [
    { section_id: "sec-2", sentiment: "negative", rationale: "Costs are high and uneven." },
    { section_id: "sec-1", sentiment: "positive", rationale: "Field results are encouraging." },
  ],
  sources: [
    { label: "S1", sentiment: "positive", rationale: "Reports strong cold-weather output." },
    { label: "S2", sentiment: "neutral", rationale: "Lists costs without judging them." },
  ],
  overall: {
    sentiment: "neutral",
    justification: "Heat pumps perform well in the cold, but installation costs hold them back.",
  },
  recommendations: {
    takeaways: [
      {
        text: "Cold-climate heat pumps work below freezing.",
        section_ids: ["sec-1"],
        source_labels: ["S1"],
      },
    ],
    opportunities: [
      {
        text: "Regions with low tariffs gain the most.",
        section_ids: ["sec-2"],
        source_labels: ["S1"],
      },
    ],
    risks: [
      {
        text: "Installation costs vary widely.",
        section_ids: ["sec-2"],
        source_labels: ["S2"],
      },
    ],
    next_steps: [],
  },
  missing: [],
  dropped_items: 0,
};

const notFound = () => HttpResponse.json({ error: "not_found", request_id: null }, { status: 404 });

/**
 * Analysis API (RP-37) mocks. An unknown report is a 404, as the backend returns. The job's
 * outcome arrives on the report's event stream, faked in tests with src/test/fakeEventSource.ts.
 */
export const analysisHandlers = [
  http.get("/api/reports/:reportId/analysis", ({ params }) =>
    params.reportId === sampleReport.id ? HttpResponse.json(sampleAnalysis) : notFound(),
  ),
  http.post("/api/reports/:reportId/analysis", ({ params }) =>
    params.reportId === sampleReport.id ? new HttpResponse(null, { status: 202 }) : notFound(),
  ),
];
