import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { Provider } from "react-redux";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import type { Analysis } from "../api/analysis";
import { formatResetTime } from "../api/errors";
import { sampleAnalysis } from "../mocks/analysis";
import { sampleReport } from "../mocks/reports";
import { server } from "../mocks/server";
import { FakeEventSource } from "../test/fakeEventSource";
import { renderWithStore } from "../test/render";
import { ANALYSIS_WAIT_MS, AnalysisPanel } from "./AnalysisPanel";

// Behaviours (RP-38): overall, section (in report order) and source sentiment with their
// justifications, and recommendations by group, all as plain text; no analysis yet (null) → an
// empty state, and Run posts, stays locked until the job's `analysis` event, then reads the new
// analysis; a stale analysis shows a banner whose re-run does the same, and a report change
// re-reads `stale`; a failed job shows its message, while events from before the click (replay)
// don't end the wait; a 429 shows the reset time and a 409 the server's message; refs and
// sentiments for sections or sources the report doesn't have are ignored (section ids match
// dashed or hex); waiting gives up after ANALYSIS_WAIT_MS. Ref navigation into the page is
// covered in pages/Report.test.tsx, where the targets exist.

beforeEach(() => {
  FakeEventSource.install();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const sections = [...sampleReport.sections].sort((a, b) => a.position - b.position);

/**
 * Renders the panel. Unless `replay` is false, the report's stream opens and replays its history
 * (one status event, id 1), which Run waits for.
 */
function renderPanel({ updatedAt = sampleReport.updated_at, replay = true } = {}) {
  const panel = (at: string) => (
    <AnalysisPanel
      reportId={sampleReport.id}
      reportUpdatedAt={at}
      sections={sections}
      sources={sampleReport.sources}
    />
  );
  const view = renderWithStore(panel(updatedAt));
  if (replay) {
    const source = FakeEventSource.latest();
    source.open();
    source.emit("status", { status: "awaiting_feedback" }, 1);
  }
  const setUpdatedAt = (at: string) =>
    view.rerender(<Provider store={view.store}>{panel(at)}</Provider>);
  return { ...view, setUpdatedAt };
}

/** Serves a GET response; `null` is "no analysis yet". */
function serveAnalysis(analysis: Analysis | null) {
  server.use(http.get("/api/reports/:reportId/analysis", () => HttpResponse.json(analysis)));
}

/** The worker reports the job's outcome on the report's stream. */
function jobEvent(data: object, id: number) {
  const source = FakeEventSource.latest();
  if (source.readyState !== FakeEventSource.OPEN) source.open();
  source.emit("analysis", data, id);
}

function recordRuns() {
  const runs: string[] = [];
  server.events.on("request:start", ({ request }) => {
    if (request.method === "POST") runs.push(new URL(request.url).pathname);
  });
  return runs;
}

/** Counts GETs of the analysis. */
function recordGets() {
  let count = 0;
  server.events.on("request:start", ({ request }) => {
    if (request.method === "GET" && request.url.endsWith("/analysis")) count += 1;
  });
  return () => count;
}

const analysing = /^Analysing the report…/;
const list = (name: string) => screen.getByRole("list", { name });

test("shows overall, section and source sentiment with justifications, and recommendations", async () => {
  renderPanel();

  expect(await screen.findByText(sampleAnalysis.overall!.justification)).toBeInTheDocument();
  // Sections follow the report's order (Performance first), not the result's.
  const bySection = within(list("Sentiment by section")).getAllByRole("listitem");
  expect(bySection.map((li) => li.textContent)).toEqual([
    "PerformancePositiveField results are encouraging.",
    "CostsNegativeCosts are high and uneven.",
  ]);
  const bySource = within(list("Sentiment by source")).getAllByRole("listitem");
  expect(bySource.map((li) => li.textContent)).toEqual([
    "[1]Cold-climate heat pump field studyPositiveReports strong cold-weather output.",
    "[2]Heat pump installation cost surveyNeutralLists costs without judging them.",
  ]);

  const risks = within(list("Risks")).getByRole("listitem");
  expect(risks).toHaveTextContent("Installation costs vary widely.");
  expect(within(risks).getByRole("button", { name: "Go to section: Costs" })).toBeInTheDocument();
  expect(
    within(risks).getByRole("button", { name: "Go to source [2]: Heat pump installation cost survey" }),
  ).toBeInTheDocument();
  // An empty group is left out.
  expect(screen.queryByRole("heading", { name: "Next steps" })).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled();
});

test("with no analysis yet, Run posts and waits for the job's event", async () => {
  serveAnalysis(null);
  const runs = recordRuns();
  renderPanel();

  expect(await screen.findByText(/^No analysis yet\./)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Run analysis" }));

  expect(await screen.findByText(analysing)).toBeInTheDocument();
  expect(runs).toEqual(["/api/reports/rep-1/analysis"]);
  // The server keeps no running state, so the page locks Run until the job reports.
  expect(screen.getByRole("button", { name: "Run analysis" })).toBeDisabled();

  serveAnalysis(sampleAnalysis);
  jobEvent({ status: "done", analysis_id: sampleAnalysis.id }, 4);
  expect(await screen.findByRole("button", { name: "Run again" })).toBeEnabled();
  expect(screen.queryByText(analysing)).not.toBeInTheDocument();
  expect(list("Sentiment by section")).toBeInTheDocument();
});

test("a failed job shows its message; events from before the click don't end the wait", async () => {
  renderPanel({ replay: false });
  const runAgain = await screen.findByRole("button", { name: "Run again" });
  // Run waits for the stream's history, so the click's `since` comes after it.
  expect(runAgain).toBeDisabled();
  jobEvent({ status: "done", analysis_id: sampleAnalysis.id }, 1);
  expect(runAgain).toBeEnabled();

  fireEvent.click(runAgain);
  expect(await screen.findByText(analysing)).toBeInTheDocument();
  // A later replay of the shown analysis (a reconnect) isn't this run's outcome either.
  jobEvent({ status: "done", analysis_id: sampleAnalysis.id }, 2);
  expect(screen.getByText(analysing)).toBeInTheDocument();

  const failure = "The analysis could not be completed. Try again later.";
  jobEvent({ status: "failed", message: failure }, 5);
  expect(await screen.findByRole("alert")).toHaveTextContent(failure);
  expect(screen.queryByText(analysing)).not.toBeInTheDocument();

  // Run again: that failure is older than the click, so it doesn't end the new wait.
  fireEvent.click(screen.getByRole("button", { name: "Run again" }));
  expect(await screen.findByText(analysing)).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();

  serveAnalysis({ ...sampleAnalysis, id: "an-2" });
  jobEvent({ status: "done", analysis_id: "an-2" }, 6);
  await waitFor(() => expect(screen.queryByText(analysing)).not.toBeInTheDocument());
  expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled();
});

test("a stale analysis shows a banner whose re-run waits for the new analysis", async () => {
  const runs = recordRuns();
  const { setUpdatedAt } = renderPanel();
  await screen.findByRole("button", { name: "Run again" });
  expect(screen.queryByText(/has changed since this analysis ran/)).not.toBeInTheDocument();

  // A revision changes the report, so `stale` is read again.
  serveAnalysis({ ...sampleAnalysis, stale: true });
  setUpdatedAt("2026-11-30T10:00:00Z");
  const banner = (await screen.findByText(/has changed since this analysis ran/)).closest(
    "[role=alert]",
  ) as HTMLElement;
  fireEvent.click(within(banner).getByRole("button", { name: "Re-run analysis" }));

  expect(await screen.findByText(analysing)).toBeInTheDocument();
  expect(runs).toEqual(["/api/reports/rep-1/analysis"]);
  expect(within(banner).getByRole("button", { name: "Re-run analysis" })).toBeDisabled();

  serveAnalysis({ ...sampleAnalysis, id: "an-2", stale: false });
  jobEvent({ status: "done", analysis_id: "an-2" }, 3);
  await waitFor(() =>
    expect(screen.queryByText(/has changed since this analysis ran/)).not.toBeInTheDocument(),
  );
  expect(screen.queryByText(analysing)).not.toBeInTheDocument();
});

test.each([
  [
    "429 quota, with its reset time",
    429,
    { error: "Daily analysis limit reached.", request_id: "r1", reset_at: "2026-12-01T00:00:00Z" },
    `Daily analysis limit reached. You can run another analysis after ${formatResetTime("2026-12-01T00:00:00Z")}.`,
  ],
  [
    "409 nothing finished yet",
    409,
    { error: "The report has no finished section to analyse yet.", request_id: "r2" },
    "The report has no finished section to analyse yet.",
  ],
])("a refused run shows the server's message (%s)", async (_name, status, body, message) => {
  serveAnalysis(null);
  server.use(
    http.post("/api/reports/:reportId/analysis", () => HttpResponse.json(body, { status })),
  );
  renderPanel();
  await screen.findByText(/^No analysis yet\./); // Run is locked until the analysis has loaded

  fireEvent.click(screen.getByRole("button", { name: "Run analysis" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(screen.queryByText(analysing)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Run analysis" })).toBeEnabled();
});

test("refs and sentiments the report doesn't have are ignored; plain text only", async () => {
  const hexCosts = "SEC2"; // `sec-2` without dashes, upper case: still the Costs section
  serveAnalysis({
    ...sampleAnalysis,
  sections: [
      { section_id: hexCosts, sentiment: "negative", rationale: "<b>Costly</b>" },
      { section_id: "sec-removed", sentiment: "positive", rationale: "Gone section." },
      { section_id: "sec-1", sentiment: "ecstatic" as "positive", rationale: "Bad label." },
    ],
    sources: [
      { label: "S2", sentiment: "neutral", rationale: "Known source." },
      { label: "S9", sentiment: "negative", rationale: "Unknown source." },
    ],
    overall: null,
    recommendations: {
      takeaways: [
        { text: "Only known refs.", section_ids: ["sec-removed", "sec-1"], source_labels: ["S9", "S1"] },
        { text: "No known refs.", section_ids: ["sec-removed"], source_labels: ["S9"] },
      ],
      opportunities: [],
      risks: [],
      next_steps: [],
    },
    missing: [
      { part: "overall", reason: "llm_failed" },
      { part: `section:${hexCosts}`, reason: "llm_failed" },
      { part: "section:sec-removed", reason: "llm_failed" },
      { part: "source:S1", reason: "llm_failed" },
      { part: "source:S9", reason: "llm_failed" },
    ],
  });
  renderPanel();

  const bySection = within(await screen.findByRole("list", { name: "Sentiment by section" }));
  expect(bySection.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    "CostsNegative<b>Costly</b>",
  ]);
  expect(document.querySelector("b")).toBeNull();
  expect(within(list("Sentiment by source")).getAllByRole("listitem")).toHaveLength(1);
  expect(screen.queryByText("Unknown source.")).not.toBeInTheDocument();
  expect(screen.getByText("No overall sentiment.")).toBeInTheDocument();

  const [known, none] = within(list("Key takeaways")).getAllByRole("listitem");
  expect(within(known).getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
    "Go to section: Performance",
    "Go to source [1]: Cold-climate heat pump field study",
  ]);
  expect(none).toHaveTextContent("No known refs.");
  expect(within(none).queryByRole("button")).not.toBeInTheDocument();
  expect(screen.getByRole("note")).toHaveTextContent(
    'Some parts could not be produced: the overall sentiment, the "Costs" section, source [1].',
  );
});

test("waiting stops after a while, and a late result still shows", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const gets = recordGets();
  renderPanel();
  fireEvent.click(await screen.findByRole("button", { name: "Run again" }));
  expect(await screen.findByText(analysing)).toBeInTheDocument();

  await act(() => vi.advanceTimersByTimeAsync(ANALYSIS_WAIT_MS));

  expect(await screen.findByText(/taking longer than expected/)).toBeInTheDocument();
  expect(screen.queryByText(analysing)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled();
  // The timeout reads the analysis once more, in case only the event was lost.
  await waitFor(() => expect(gets()).toBe(2));

  serveAnalysis({ ...sampleAnalysis, id: "an-2", stale: true });
  jobEvent({ status: "done", analysis_id: "an-2" }, 3);
  expect(await screen.findByText(/has changed since this analysis ran/)).toBeInTheDocument();
  expect(screen.queryByText(/taking longer than expected/)).not.toBeInTheDocument();
});

test("a failed load says so, unlike no analysis yet", async () => {
  server.use(
    http.get("/api/reports/:reportId/analysis", () =>
      HttpResponse.json({ error: "internal", request_id: "r3" }, { status: 500 }),
    ),
  );
  renderPanel();

  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the analysis.");
  expect(screen.queryByText(/^No analysis yet\./)).not.toBeInTheDocument();
});
