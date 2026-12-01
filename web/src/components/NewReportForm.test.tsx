import { fireEvent, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { expect, test } from "vitest";

import { formatResetTime } from "../api/errors";
import { sampleQuota } from "../mocks/handlers";
import { server } from "../mocks/server";
import { renderWithStore } from "../test/render";
import { NewReportForm } from "./NewReportForm";

// Behaviours: remaining quota shown; topic 5-200 chars validated before any request; a valid
// topic is trimmed and sent, then the new report's page opens; a 429 shows the reset time; an
// exhausted quota disables the button; any other server error shows its message.

const RESET_AT = "2026-12-01T00:00:00Z";

function topicField() {
  return screen.getByLabelText("Research topic");
}

function submit() {
  fireEvent.click(screen.getByRole("button", { name: "Start research" }));
}

function recordPosts() {
  const bodies: unknown[] = [];
  server.events.on("request:start", async ({ request }) => {
    if (request.method === "POST") bodies.push(await request.clone().json());
  });
  return bodies;
}

test("shows how many reports are left today", async () => {
  renderWithStore(<NewReportForm />, { router: true });
  expect(await screen.findByText("2 of 3 reports left today")).toBeInTheDocument();
});

test.each([
  ["a", "Use at least 5 characters."],
  ["    abc    ", "Use at least 5 characters."], // whitespace doesn't count
  ["x".repeat(201), "Use at most 200 characters."],
])("rejects topic %j without calling the server", async (topic, message) => {
  const posts = recordPosts();
  renderWithStore(<NewReportForm />, { router: true });

  fireEvent.change(topicField(), { target: { value: topic } });
  submit();

  expect(await screen.findByText(message)).toBeInTheDocument();
  expect(posts).toEqual([]);
});

test("sends a valid topic trimmed, then opens the new report", async () => {
  const posts = recordPosts();
  const { router } = renderWithStore(<NewReportForm />, { router: true });

  fireEvent.change(topicField(), { target: { value: "  Heat pumps in cold climates  " } });
  submit();

  await waitFor(() => expect(router!.state.location.pathname).toBe("/reports/r-new"));
  expect(posts).toEqual([{ topic: "Heat pumps in cold climates" }]);
});

test("a 429 shows when the quota resets", async () => {
  server.use(
    http.post("/api/reports", () =>
      HttpResponse.json(
        { error: "Daily report limit reached", request_id: "req-1", reset_at: RESET_AT },
        { status: 429 },
      ),
    ),
  );
  renderWithStore(<NewReportForm />, { router: true });

  fireEvent.change(topicField(), { target: { value: "Heat pumps in cold climates" } });
  submit();

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("You've used today's report limit");
  expect(alert).toHaveTextContent(formatResetTime(RESET_AT));
  expect(topicField()).toHaveValue("Heat pumps in cold climates"); // kept for later
});

test("an exhausted quota disables the button and shows the reset time", async () => {
  server.use(
    http.get("/api/quota", () =>
      HttpResponse.json({ ...sampleQuota, reports_used: 3, reset_at: RESET_AT }),
    ),
  );
  renderWithStore(<NewReportForm />, { router: true });

  expect(await screen.findByText("0 of 3 reports left today")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start research" })).toBeDisabled();
  expect(screen.getByRole("alert")).toHaveTextContent(formatResetTime(RESET_AT));
});

test("a 429 without a reset time shows the server's message instead", async () => {
  server.use(
    http.post("/api/reports", () =>
      HttpResponse.json(
        { error: "The service has reached today's usage budget", request_id: "r", reset_at: null },
        { status: 429 },
      ),
    ),
  );
  renderWithStore(<NewReportForm />, { router: true });

  fireEvent.change(topicField(), { target: { value: "Heat pumps in cold climates" } });
  submit();

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The service has reached today's usage budget",
  );
});

test("shows the server's error message", async () => {
  server.use(
    http.post("/api/reports", () =>
      HttpResponse.json({ error: "The research service is busy", request_id: "r" }, { status: 503 }),
    ),
  );
  renderWithStore(<NewReportForm />, { router: true });

  fireEvent.change(topicField(), { target: { value: "Heat pumps in cold climates" } });
  submit();

  expect(await screen.findByRole("alert")).toHaveTextContent("The research service is busy");
});
