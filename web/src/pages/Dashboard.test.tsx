import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { expect, test } from "vitest";

import type { ReportStatus, ReportSummary } from "../api/reports";
import { server } from "../mocks/server";
import { renderWithStore } from "../test/render";
import { Dashboard } from "./Dashboard";

// Behaviours: every status renders its chip, and each topic links to its report; delete needs
// confirmation (cancel sends nothing, confirm deletes that report); a failed delete keeps the
// dialog open with the error; the empty list and a load error each get their own message.

const STATUS_LABELS: [ReportStatus, string][] = [
  ["queued", "Queued"],
  ["planning", "Planning"],
  ["awaiting_outline", "Outline ready"],
  ["researching", "Researching"],
  ["awaiting_feedback", "Ready for review"],
  ["revising", "Revising"],
  ["done", "Done"],
  ["failed", "Failed"],
];

function report(id: string, topic: string, status: ReportStatus): ReportSummary {
  return { id, topic, status, created_at: "2026-11-30T08:00:00Z", updated_at: "2026-11-30T08:00:00Z" };
}

function serveReports(reports: ReportSummary[]) {
  server.use(http.get("/api/reports", () => HttpResponse.json(reports)));
}

function recordDeletes() {
  const paths: string[] = [];
  server.events.on("request:start", ({ request }) => {
    if (request.method === "DELETE") paths.push(new URL(request.url).pathname);
  });
  return paths;
}

test("every report status renders its chip, and each topic opens its report", async () => {
  serveReports(STATUS_LABELS.map(([status], i) => report(`r${i}`, `Topic ${i}`, status)));
  const { router } = renderWithStore(<Dashboard />, { router: true });

  const table = await screen.findByRole("table", { name: "Reports" });
  STATUS_LABELS.forEach(([, label], i) => {
    const link = within(table).getByRole("link", { name: `Topic ${i}` });
    expect(link).toHaveAttribute("href", `/reports/r${i}`);
    const row = link.closest("tr")!;
    expect(within(row as HTMLElement).getByText(label)).toBeInTheDocument();
  });

  fireEvent.click(within(table).getByRole("link", { name: "Topic 2" }));
  await waitFor(() => expect(router!.state.location.pathname).toBe("/reports/r2"));
});

test("delete asks for confirmation first", async () => {
  const deletes = recordDeletes();
  serveReports([report("r-1", "Heat pumps", "done"), report("r-2", "Solar tariffs", "done")]);
  renderWithStore(<Dashboard />, { router: true });

  fireEvent.click(await screen.findByRole("button", { name: "Delete report: Heat pumps" }));
  const dialog = screen.getByRole("dialog");
  expect(dialog).toHaveTextContent('"Heat pumps"');
  expect(dialog).toHaveTextContent("can't be undone");

  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  expect(deletes).toEqual([]);

  fireEvent.click(screen.getByRole("button", { name: "Delete report: Heat pumps" }));
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  expect(deletes).toEqual(["/api/reports/r-1"]);
});

test("a failed delete keeps the dialog open and shows the error", async () => {
  serveReports([report("r-1", "Heat pumps", "done")]);
  server.use(
    http.delete("/api/reports/:id", () =>
      HttpResponse.json({ error: "Report is busy, try again", request_id: "r" }, { status: 409 }),
    ),
  );
  renderWithStore(<Dashboard />, { router: true });

  fireEvent.click(await screen.findByRole("button", { name: "Delete report: Heat pumps" }));
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

  const dialog = screen.getByRole("dialog");
  expect(await within(dialog).findByRole("alert")).toHaveTextContent("Report is busy, try again");
});

test("an empty list invites the first report", async () => {
  serveReports([]);
  renderWithStore(<Dashboard />, { router: true });
  expect(await screen.findByText(/No reports yet/)).toBeInTheDocument();
});

test("a load error offers a retry", async () => {
  server.use(http.get("/api/reports", () => HttpResponse.json({ error: "Database unavailable", request_id: "r" }, { status: 503 })));
  renderWithStore(<Dashboard />, { router: true });

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Database unavailable");
  expect(within(alert).getByRole("button", { name: "Try again" })).toBeInTheDocument();
});
