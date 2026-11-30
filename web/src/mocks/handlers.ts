import { http, HttpResponse } from "msw";

import type { Schemas } from "../api/baseApi";
import type { Quota, ReportSummary } from "../api/reports";
import { analysisHandlers } from "./analysis";
import { chatHandlers } from "./chat";
import { reportHandlers } from "./reports";

export const sampleReports: ReportSummary[] = [
  {
    id: "r-done",
    topic: "Battery swapping for electric scooters in India",
    status: "done",
    created_at: "2026-11-29T09:15:00Z",
    updated_at: "2026-11-29T09:21:00Z",
  },
  {
    id: "r-outline",
    topic: "Heat pumps in cold climates",
    status: "awaiting_outline",
    created_at: "2026-11-30T08:00:00Z",
    updated_at: "2026-11-30T08:01:00Z",
  },
];

export const sampleQuota: Quota = {
  reports_used: 1,
  reports_per_day: 3,
  reset_at: "2026-12-01T00:00:00Z",
};

/** Default happy-path responses. Tests override one with `server.use(...)`. */
export const handlers = [
  http.get("/api/health", () => HttpResponse.json<Schemas["Health"]>({ status: "ok" })),
  http.get("/api/ready", () =>
    HttpResponse.json<Schemas["Readiness"]>({ status: "ok", database: "ok", redis: "ok" }),
  ),
  http.get("/api/reports", () => HttpResponse.json(sampleReports)),
  http.get("/api/quota", () => HttpResponse.json(sampleQuota)),
  http.post("/api/reports", async ({ request }) => {
    const { topic } = (await request.json()) as { topic: string };
    const now = new Date().toISOString();
    return HttpResponse.json<ReportSummary>(
      { id: "r-new", topic, status: "queued", created_at: now, updated_at: now },
      { status: 201 },
    );
  }),
  http.delete("/api/reports/:id", () => new HttpResponse(null, { status: 204 })),
  // RP-26 (live progress). The report's event stream is an EventSource, faked in tests with
  // src/test/fakeEventSource.ts because jsdom has no EventSource.
  http.post("/api/reports/:id/retry", () => new HttpResponse(null, { status: 202 })),
  ...reportHandlers,
  ...chatHandlers,
  ...analysisHandlers,
];
