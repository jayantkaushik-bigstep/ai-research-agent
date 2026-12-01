import { http, HttpResponse } from "msw";

import type { ReportDetail, SectionVersion } from "../api/reports";

/** Synthetic report fixture for the MSW mocks and tests. */
export const sampleReport: ReportDetail = {
  id: "rep-1",
  topic: "Heat pumps in cold climates",
  status: "awaiting_feedback",
  kb_ingested: false,
  outline: null,
  created_at: "2026-11-30T09:00:00Z",
  updated_at: "2026-11-30T09:20:00Z",
  sections: [
    {
      id: "sec-2",
      position: 1,
      title: "Costs",
      content: "Installation costs vary widely by region [2]. Running costs depend on tariffs [1].",
      version: 2,
      status: "ready",
      source_labels: ["S1", "S2"],
      claims: [
        {
          id: "c-3",
          sentence: "Installation costs vary widely by region.",
          source_label: "S2",
          verdict: "supported",
          note: null,
        },
        {
          id: "c-4",
          sentence: "Running costs depend on tariffs.",
          source_label: "S1",
          verdict: "unverified",
          note: null,
        },
      ],
    },
    {
      id: "sec-1",
      position: 0,
      title: "Performance",
      content:
        "Modern heat pumps keep working well below freezing [1]. " +
        "Efficiency drops as the outdoor temperature falls [1][2].",
      version: 1,
      status: "ready",
      source_labels: ["S1", "S2"],
      claims: [
        {
          id: "c-1",
          sentence: "Modern heat pumps keep working well below freezing.",
          source_label: "S1",
          verdict: "supported",
          note: null,
        },
        {
          id: "c-2",
          sentence: "Efficiency drops as the outdoor temperature falls.",
          source_label: "S2",
          verdict: "supported",
          note: null,
        },
      ],
    },
  ],
  sources: [
    {
      id: "src-1",
      label: "S1",
      url: "https://energy.example.test/heat-pumps/cold",
      domain: "energy.example.test",
      title: "Cold-climate heat pump field study",
    },
    {
      id: "src-2",
      label: "S2",
      url: "https://costs.example.test/report",
      domain: "costs.example.test",
      title: "Heat pump installation cost survey",
    },
  ],
  clarification: null,
};

export const sampleVersions: Record<string, SectionVersion[]> = {
  "sec-2": [
    {
      version: 1,
      content: "Installation costs are high [2].",
      change_request: null,
      created_at: "2026-11-30T09:10:00Z",
    },
    {
      version: 2,
      content: sampleReport.sections[0].content,
      change_request: "Add running costs",
      created_at: "2026-11-30T09:20:00Z",
    },
  ],
  "sec-1": [
    {
      version: 1,
      content: sampleReport.sections[1].content,
      change_request: null,
      created_at: "2026-11-30T09:10:00Z",
    },
  ],
};

const notFound = () => HttpResponse.json({ error: "not_found", request_id: null }, { status: 404 });

/** Reports API (RP-21) mocks. An unknown report or section is a 404, as the backend returns. */
export const reportHandlers = [
  http.post("/api/reports/:reportId/feedback", ({ params }) =>
    params.reportId === sampleReport.id ? new HttpResponse(null, { status: 202 }) : notFound(),
  ),
  http.post("/api/reports/:reportId/outline", ({ params }) =>
    params.reportId === sampleReport.id ? new HttpResponse(null, { status: 202 }) : notFound(),
  ),
  http.post("/api/reports/:reportId/finalize", ({ params }) =>
    params.reportId === sampleReport.id ? new HttpResponse(null, { status: 202 }) : notFound(),
  ),
  http.get("/api/reports/:reportId", ({ params }) =>
    params.reportId === sampleReport.id ? HttpResponse.json(sampleReport) : notFound(),
  ),
  http.get("/api/reports/:reportId/sections/:sectionId/versions", ({ params }) => {
    const versions = sampleVersions[String(params.sectionId)];
    const known = params.reportId === sampleReport.id && versions;
    return known ? HttpResponse.json(versions) : notFound();
  }),
];
