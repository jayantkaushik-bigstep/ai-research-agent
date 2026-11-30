import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { createMemoryRouter } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { App } from "../App";
import { ACTIVE_POLL_MS, type ReportDetail, type ReportSection } from "../api/reports";
import { routes } from "../app/routes";
import { makeStore } from "../app/store";
import { sampleReport } from "../mocks/reports";
import { server } from "../mocks/server";
import { FakeEventSource } from "../test/fakeEventSource";

// Behaviours: sections in outline order with references; unknown report → not found. Feedback
// (RP-29): every section has "Request change" and the report has a feedback box and Finalize
// while it awaits feedback; a section request sends its section_id; while revising only the
// targeted sections show as updating and feedback and Finalize are locked; once a request is
// accepted the page locks and refreshes until the worker picks it up; the clarification question
// shows inline as plain text and answering it sends report feedback; Finalize asks first, then
// posts, locks and refreshes until the report is done; a finalized report has no feedback
// controls. Refreshes are driven with fake timers (polling every ACTIVE_POLL_MS). Analysis
// (RP-38): its refs scroll to and focus the section heading or the reference they point to.

beforeEach(() => {
  FakeEventSource.install(); // the analysis panel follows the report's event stream
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/** Fake timers that still advance on their own, so MUI transitions and MSW keep working. */
function useFakeClock() {
  vi.useFakeTimers({ shouldAdvanceTime: true });
}

const nextPoll = () => vi.advanceTimersByTimeAsync(ACTIVE_POLL_MS);

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(<App store={makeStore()} router={router} />);
}

/** Serves the sample report with changes; sections are patched by id. */
function serveReport(
  changes: Partial<Omit<ReportDetail, "sections">>,
  sections: Record<string, Partial<ReportSection>> = {},
) {
  const report: ReportDetail = {
    ...sampleReport,
    ...changes,
    sections: sampleReport.sections.map((s) => ({ ...s, ...sections[s.id] })),
  };
  server.use(http.get("/api/reports/:reportId", () => HttpResponse.json(report)));
}

function recordPosts() {
  const posts: { path: string; body: unknown }[] = [];
  server.events.on("request:start", async ({ request }) => {
    if (request.method !== "POST") return;
    const text = await request.clone().text();
    posts.push({ path: new URL(request.url).pathname, body: text ? JSON.parse(text) : null });
  });
  return posts;
}

const region = (name: string) => screen.getByRole("region", { name });
const finalizeButton = () => screen.getByRole("button", { name: "Finalize report" });
const reportField = () =>
  within(screen.getByRole("form", { name: "Feedback on the report" })).getByRole("textbox");

test("renders the report's sections in outline order, its references, analysis, then the chat", async () => {
  renderAt("/reports/rep-1");

  expect(
    await screen.findByRole("heading", { level: 1, name: "Heat pumps in cold climates" }),
  ).toBeInTheDocument();
  const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
  expect(headings).toEqual([
    "Performance",
    "Costs",
    "References",
    "Analysis",
    "Ask about this report",
  ]);
  expect(screen.getAllByRole("button", { name: /^Citation 1:/ })).toHaveLength(3);
  // Awaiting feedback: every section takes a change request; the report takes one and Finalize.
  for (const title of ["Performance", "Costs"]) {
    expect(screen.getByRole("button", { name: `Request change to ${title}` })).toBeEnabled();
  }
  expect(reportField()).toBeEnabled();
  expect(finalizeButton()).toBeEnabled();
  expect(screen.queryByText("Revising…")).not.toBeInTheDocument();
  // The report isn't ingested yet, so the chat offers to prepare it.
  expect(screen.getByRole("button", { name: "Prepare for questions" })).toBeInTheDocument();
});

test("an unknown report shows not found", async () => {
  renderAt("/reports/nope");

  expect(await screen.findByText("Report not found.")).toBeInTheDocument();
});

test("Request change on a section sends that section's id, then locks until revising", async () => {
  useFakeClock();
  const posts = recordPosts();
  renderAt("/reports/rep-1");
  const requestCosts = await screen.findByRole("button", { name: "Request change to Costs" });

  // Cancel closes the box and gives focus back to the button.
  fireEvent.click(requestCosts);
  expect(requestCosts).toHaveAttribute("aria-expanded", "true");
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(requestCosts).toHaveFocus();

  fireEvent.click(requestCosts);
  const form = screen.getByRole("form", { name: "Request a change to Costs" });
  fireEvent.change(within(form).getByRole("textbox"), { target: { value: "Add 2025 prices" } });
  fireEvent.click(within(form).getByRole("button", { name: "Send" }));

  // Accepted, but the worker hasn't started: everything stays locked.
  expect(await screen.findByText("Feedback sent. Starting the revision…")).toBeInTheDocument();
  expect(screen.queryByRole("form", { name: "Request a change to Costs" })).toBeNull();
  expect(screen.getByRole("heading", { level: 2, name: "Costs" })).toHaveFocus();
  expect(posts).toEqual([
    {
      path: "/api/reports/rep-1/feedback",
      body: { message: "Add 2025 prices", section_id: "sec-2" },
    },
  ]);
  expect(requestCosts).toBeDisabled();
  expect(finalizeButton()).toBeDisabled();

  // The next refresh shows the worker revising the targeted section.
  serveReport({ status: "revising", updated_at: "2026-11-30T09:30:00Z" }, {
    "sec-2": { status: "drafting" },
  });
  await nextPoll();
  expect(await screen.findByText("Revising 1 section…")).toBeInTheDocument();
  expect(within(region("Costs")).getByText("Revising…")).toBeInTheDocument();
});

test.each([
  ["one targeted section", { "sec-2": { status: "drafting" } }, ["Costs"], "Revising 1 section…"],
  [
    "a section the request adds",
    { "sec-2": { status: "pending" } },
    ["Costs"],
    "Revising 1 section…",
  ],
  ["targets not picked yet", {}, [], "Working out which sections your feedback affects…"],
] as const)(
  "while revising (%s) only targeted sections show as updating",
  async (_name, sections, updating, status) => {
    useFakeClock();
    serveReport({ status: "revising" }, sections);
    renderAt("/reports/rep-1");

    await screen.findByText(status);
    for (const title of ["Performance", "Costs"]) {
      const section = region(title);
      const targeted = (updating as readonly string[]).includes(title);
      expect(within(section).queryByText("Revising…") !== null).toBe(targeted);
      expect(section.getAttribute("aria-busy")).toBe(targeted ? "true" : null);
      expect(within(section).getByRole("button", { name: /^Request change/ })).toBeDisabled();
    }
    expect(finalizeButton()).toBeDisabled();
    fireEvent.change(reportField(), { target: { value: "More detail" } });
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();

    // When the revision ends, the next refresh unlocks the page and the spinners go.
    serveReport({ updated_at: "2026-11-30T09:40:00Z" });
    await nextPoll();
    await waitFor(() => expect(finalizeButton()).toBeEnabled());
    expect(screen.queryByText("Revising…")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
  },
);

test("analysis refs scroll to and focus the section or source they point to", async () => {
  const scrolled: Element[] = [];
  const scrollIntoView = vi.fn(function (this: Element) {
    scrolled.push(this);
  });
  Element.prototype.scrollIntoView = scrollIntoView; // jsdom has no scrolling
  try {
    renderAt("/reports/rep-1");
    const risks = within(await screen.findByRole("list", { name: "Risks" }));

    fireEvent.click(risks.getByRole("button", { name: "Go to section: Costs" }));
    const costs = screen.getByRole("heading", { level: 2, name: "Costs" });
    expect(scrolled).toEqual([costs]);
    expect(costs).toHaveFocus();

    fireEvent.click(risks.getByRole("button", { name: /^Go to source \[2\]/ }));
    const reference = within(region("References")).getAllByRole("listitem")[1];
    expect(reference).toHaveTextContent("Heat pump installation cost survey");
    expect(scrolled).toEqual([costs, reference]);
    expect(reference).toHaveFocus();
  } finally {
    delete (Element.prototype as Partial<Element>).scrollIntoView;
  }
});

test("the clarification question shows inline as text and can be answered", async () => {
  const question = "Which section do you mean: <b>Costs</b> or Performance?";
  serveReport({ clarification: question });
  const posts = recordPosts();
  renderAt("/reports/rep-1");

  const shown = await screen.findByText(question);
  expect(shown.closest("[role=status]")).toHaveTextContent("Your last request needs more detail");
  expect(shown.querySelector("b")).toBeNull();
  const answer = screen.getByRole("textbox", { name: "Your answer" });
  // Described by the question and still by the character count.
  expect(answer).toHaveAccessibleDescription(/Which section do you mean.*0\/2000 characters/);
  fireEvent.change(answer, { target: { value: "Costs, please" } });
  fireEvent.click(screen.getByRole("button", { name: "Send answer" }));

  await waitFor(() => expect(posts).toHaveLength(1));
  expect(posts[0]).toEqual({
    path: "/api/reports/rep-1/feedback",
    body: { message: "Costs, please" },
  });
  // Answered: the question goes away, so it can't be answered twice.
  expect(await screen.findByText("Feedback sent. Starting the revision…")).toBeInTheDocument();
  expect(screen.queryByText(question)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
});

test("Finalize asks first, then posts, locks feedback and refreshes until done", async () => {
  useFakeClock();
  const posts = recordPosts();
  renderAt("/reports/rep-1");

  fireEvent.click(await screen.findByRole("button", { name: "Finalize report" }));
  const dialog = screen.getByRole("dialog", { name: "Finalize this report?" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(posts).toEqual([]);

  fireEvent.click(finalizeButton());
  fireEvent.click(
    within(screen.getByRole("dialog", { name: "Finalize this report?" })).getByRole("button", {
      name: "Finalize",
    }),
  );

  expect(await screen.findByText("Finalizing the report…")).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(posts).toEqual([{ path: "/api/reports/rep-1/finalize", body: null }]);
  expect(finalizeButton()).toBeDisabled();
  expect(screen.getByRole("button", { name: "Request change to Costs" })).toBeDisabled();

  serveReport({ status: "done" });
  await nextPoll();
  expect(await screen.findByText("This report is finalized.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Finalize report" })).not.toBeInTheDocument();
});

test("a finalized report has no feedback controls", async () => {
  serveReport({ status: "done" });
  renderAt("/reports/rep-1");

  expect(await screen.findByText("This report is finalized.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Request change/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Finalize report" })).not.toBeInTheDocument();
  expect(screen.queryByRole("form", { name: "Feedback on the report" })).not.toBeInTheDocument();
});
