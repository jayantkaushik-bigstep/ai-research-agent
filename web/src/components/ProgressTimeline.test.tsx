import { fireEvent, render, screen } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { Provider } from "react-redux";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { makeStore } from "../app/store";
import { server } from "../mocks/server";
import { FakeEventSource } from "../test/fakeEventSource";
import { ProgressTimeline } from "./ProgressTimeline";

beforeEach(() => {
  FakeEventSource.install();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function renderTimeline(store = makeStore()) {
  render(
    <Provider store={store}>
      <ProgressTimeline reportId="r1" />
    </Provider>,
  );
  const source = FakeEventSource.latest();
  source.open();
  return source;
}

/** The step label's state, as MUI marks it. */
function stepState(label: string): "active" | "completed" | "error" | "pending" {
  const element = screen.getByText(label, { selector: ".MuiStepLabel-label" });
  if (element.classList.contains("Mui-error")) return "error";
  if (element.classList.contains("Mui-active")) return "active";
  if (element.classList.contains("Mui-completed")) return "completed";
  return "pending";
}

type Emitted = [type: string, data: object];

// The active step's label, or "" when every step is completed.
test.each<[string, Emitted[], string, string, { drop?: boolean }?]>([
  ["open, no status yet", [], "Planning", "Waiting for the run to start"],
  ["queued", [["status", { status: "queued" }]], "Planning", "Planning the outline"],
  ["planning", [["status", { status: "planning" }]], "Planning", "Planning the outline"],
  [
    "outline awaiting review",
    [["status", { status: "awaiting_outline" }]],
    "Planning",
    "Outline ready for your review",
  ],
  [
    "researching N/M sections",
    [
      ["status", { status: "researching" }],
      ["progress", { stage: "researching", completed: 2, total: 5 }],
    ],
    "Researching",
    "Researching 2/5 sections",
  ],
  [
    "verifying",
    [
      ["status", { status: "researching" }],
      ["progress", { stage: "verifying", completed: 4, total: 5 }],
    ],
    "Verifying",
    "Verifying 4/5 sections",
  ],
  ["revising", [["status", { status: "revising" }]], "Researching", "Researching"],
  ["ready", [["status", { status: "awaiting_feedback" }]], "", "Report ready"],
  ["done", [["status", { status: "done" }]], "", "Report finalized"],
  [
    "researching while reconnecting",
    [["status", { status: "researching" }]],
    "Researching",
    "Researching · Reconnecting…",
    { drop: true },
  ],
])("shows the %s step", (_case, events, activeLabel, statusText, options) => {
  const source = renderTimeline();
  events.forEach(([type, data], index) => source.emit(type, data, index + 1));
  if (options?.drop) source.drop({ retrying: true });

  expect(screen.getByRole("status")).toHaveTextContent(statusText);
  const labels = ["Planning", "Researching", "Verifying", "Ready"];
  const active = labels.indexOf(activeLabel);
  labels.forEach((label, index) => {
    const expected =
      active === -1 || index < active ? "completed" : index === active ? "active" : "pending";
    expect(stepState(label), label).toBe(expected);
  });
  expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
});

test("shows Retry on a failed run and calls the retry endpoint", async () => {
  const calls: string[] = [];
  server.use(
    http.post("/api/reports/:id/retry", ({ request }) => {
      calls.push(`${request.method} ${new URL(request.url).pathname}`);
      return new HttpResponse(null, { status: 202 });
    }),
  );
  const store = makeStore();
  const source = renderTimeline(store);
  source.emit("status", { status: "researching" }, 1);
  source.emit("status", { status: "failed" }, 2);
  // Server text is shown as text, never as markup.
  source.emit("failure", { message: "<b>Search</b> failed" }, 3);

  expect(stepState("Researching")).toBe("error");
  expect(screen.getByRole("alert")).toHaveTextContent("<b>Search</b> failed");
  expect(screen.getByRole("alert").querySelector("b")).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("Run failed");

  fireEvent.click(screen.getByRole("button", { name: "Retry" }));

  // Stays disabled after the request is accepted, until the stream reports a new status.
  expect(await screen.findByRole("button", { name: "Retrying…" })).toBeDisabled();
  await vi.waitFor(() =>
    expect(Object.values(store.getState().api.mutations)[0]?.status).toBe("fulfilled"),
  );
  expect(calls).toEqual(["POST /api/reports/r1/retry"]);
  expect(screen.getByRole("button", { name: "Retrying…" })).toBeDisabled();

  source.emit("status", { status: "researching" }, 4);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("Researching");
});

test("lets the user retry again when the retry request is refused", async () => {
  server.use(
    http.post("/api/reports/:id/retry", () =>
      HttpResponse.json({ error: "wrong_state", request_id: "req-1" }, { status: 409 }),
    ),
  );
  const source = renderTimeline();
  source.emit("status", { status: "failed" }, 1);

  fireEvent.click(screen.getByRole("button", { name: "Retry" }));

  expect(await screen.findByText(/Retry didn't go through/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
  // No server error text was sent, so the generic message is shown.
  expect(screen.getAllByRole("alert")[0]).toHaveTextContent("The run stopped with an error.");

  // The run resumes anyway (say, another tab retried) and later fails again: the old
  // refusal belongs to the earlier failure and is not shown.
  source.emit("status", { status: "researching" }, 2);
  source.emit("status", { status: "failed" }, 3);
  expect(screen.queryByText(/Retry didn't go through/)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
});
