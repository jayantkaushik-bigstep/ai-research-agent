import { fireEvent, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { expect, test, vi } from "vitest";

import { formatResetTime } from "../api/errors";
import { FEEDBACK_MAX_CHARS } from "../api/reports";
import { sampleReport } from "../mocks/reports";
import { server } from "../mocks/server";
import { renderWithStore } from "../test/render";
import { FeedbackBox } from "./FeedbackBox";

// Behaviours: a section request sends its section_id, a report request sends none, and the field
// clears / the box closes once accepted; blank or over-long input never reaches the server; a 429
// from the feedback quota and a 409 (report busy) show a message. Page wiring (Request change,
// revising, clarification, finalize) is in pages/Report.test.tsx.

const costs = { id: "sec-2", title: "Costs" };

function recordFeedback() {
  const bodies: unknown[] = [];
  server.events.on("request:start", async ({ request }) => {
    if (request.method === "POST" && request.url.endsWith("/feedback")) {
      bodies.push(await request.clone().json());
    }
  });
  return bodies;
}

const field = () => screen.getByRole("textbox");
const sendButton = () => screen.getByRole("button", { name: "Send" });

test.each([
  ["a section", costs, { message: "Add 2025 prices", section_id: "sec-2" }],
  ["the whole report", undefined, { message: "Add 2025 prices" }],
])("a request for %s is sent trimmed, then the box resets", async (_name, section, body) => {
  const posts = recordFeedback();
  const onSent = vi.fn();
  renderWithStore(<FeedbackBox reportId={sampleReport.id} section={section} onSent={onSent} />);

  fireEvent.change(field(), { target: { value: "  Add 2025 prices  " } });
  fireEvent.click(sendButton());

  await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
  expect(posts).toEqual([body]);
  expect(field()).toHaveValue("");
});

test.each([
  ["empty", "", null],
  ["whitespace only", "   \n  ", null],
  ["too long", "x".repeat(FEEDBACK_MAX_CHARS + 1), `Use at most ${FEEDBACK_MAX_CHARS} characters.`],
])("%s input can't be sent", (_name, value, message) => {
  const posts = recordFeedback();
  renderWithStore(<FeedbackBox reportId={sampleReport.id} section={costs} />);

  fireEvent.change(field(), { target: { value } });
  fireEvent.submit(field().closest("form")!);

  expect(sendButton()).toBeDisabled();
  if (message) expect(screen.getByText(message)).toBeInTheDocument();
  expect(posts).toEqual([]);
});

test("a disabled box can't send", () => {
  renderWithStore(<FeedbackBox reportId={sampleReport.id} disabled />);

  fireEvent.change(field(), { target: { value: "More detail please" } });

  expect(sendButton()).toBeDisabled();
});

const RESET_AT = "2026-12-01T00:00:00Z";

test.each([
  [
    "the per-report feedback cap (never resets)",
    429,
    { error: "Feedback limit for this report reached", request_id: "req-1", reset_at: null },
    ["Feedback limit for this report reached.", "You can still finalize the report."],
  ],
  [
    "a cap with a reset time",
    429,
    { error: "Daily limit reached.", request_id: "req-2", reset_at: RESET_AT },
    ["Daily limit reached.", `You can send more after ${formatResetTime(RESET_AT)}.`],
  ],
  [
    "a report busy with another change",
    409,
    { error: "conflict", request_id: "req-3" },
    ["The report is busy with another change."],
  ],
])("a refusal for %s shows a message and keeps the text", async (_name, status, body, texts) => {
  server.use(
    http.post("/api/reports/:reportId/feedback", () => HttpResponse.json(body, { status })),
  );
  const onSent = vi.fn();
  renderWithStore(<FeedbackBox reportId={sampleReport.id} section={costs} onSent={onSent} />);

  fireEvent.change(field(), { target: { value: "Add 2025 prices" } });
  fireEvent.click(sendButton());

  const alert = await screen.findByRole("alert");
  for (const text of texts) expect(alert).toHaveTextContent(text);
  expect(field()).toHaveValue("Add 2025 prices");
  expect(onSent).not.toHaveBeenCalled();
});
