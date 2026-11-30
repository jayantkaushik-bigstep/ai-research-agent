import type { FetchBaseQueryError } from "@reduxjs/toolkit/query";
import type { SerializedError } from "@reduxjs/toolkit";

import type { QuotaExceededBody } from "./reports";

type ApiError = FetchBaseQueryError | SerializedError | undefined;

/** The reset time from a 429 quota response, or null for any other error. */
export function quotaResetAt(error: ApiError): string | null {
  if (!error || !("status" in error) || error.status !== 429) return null;
  const body = error.data as Partial<QuotaExceededBody> | undefined;
  return typeof body?.reset_at === "string" ? body.reset_at : null;
}

/** A short message for the user. The server's `error` text is shown when it sent one. */
export function errorMessage(error: ApiError): string {
  if (!error) return "";
  if ("status" in error) {
    if (error.status === "FETCH_ERROR") return "Can't reach the server. Is the API running?";
    const body = error.data as { error?: unknown } | undefined;
    if (typeof body?.error === "string" && body.error) return body.error;
    return typeof error.status === "number"
      ? `The server returned an error (${error.status}).`
      : "Something went wrong.";
  }
  return error.message ?? "Something went wrong.";
}

/** A reset time shown to the user in their own time zone, e.g. "1 Dec, 05:30". */
export function formatResetTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}
