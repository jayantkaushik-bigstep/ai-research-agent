import { http, HttpResponse } from "msw";

import type { Schemas } from "../api/baseApi";

/** Default happy-path responses. Tests override one with `server.use(...)`. */
export const handlers = [
  http.get("/api/health", () => HttpResponse.json<Schemas["Health"]>({ status: "ok" })),
  http.get("/api/ready", () =>
    HttpResponse.json<Schemas["Readiness"]>({ status: "ok", database: "ok", redis: "ok" }),
  ),
];
