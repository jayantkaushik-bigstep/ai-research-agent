import { render, screen } from "@testing-library/react";
import { createMemoryRouter } from "react-router";
import { expect, test } from "vitest";

import { App } from "../App";
import { routes } from "../app/routes";
import { makeStore } from "../app/store";

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  render(<App store={makeStore()} router={router} />);
}

test("renders the report's sections in outline order, its references, then the chat", async () => {
  renderAt("/reports/rep-1");

  expect(
    await screen.findByRole("heading", { level: 1, name: "Heat pumps in cold climates" }),
  ).toBeInTheDocument();
  const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
  expect(headings).toEqual(["Performance", "Costs", "References", "Ask about this report"]);
  expect(screen.getAllByRole("button", { name: /^Citation 1:/ })).toHaveLength(3);
  // The finished report isn't ingested yet, so the chat offers to prepare it.
  expect(screen.getByRole("button", { name: "Prepare for questions" })).toBeInTheDocument();
});

test("an unknown report shows not found", async () => {
  renderAt("/reports/nope");

  expect(await screen.findByText("Report not found.")).toBeInTheDocument();
});
