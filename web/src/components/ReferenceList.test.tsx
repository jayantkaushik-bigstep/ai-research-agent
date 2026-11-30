import { render, screen, within } from "@testing-library/react";
import { expect, test } from "vitest";

import type { ReportSource } from "../api/reports";
import { ReferenceList } from "./ReferenceList";

function source(n: number, url = `https://site${n}.example.test/page`): ReportSource {
  const domain = `site${n}.example.test`;
  return { id: `src-${n}`, label: `S${n}`, url, domain, title: `Source ${n}` };
}

test("a very long list renders every source, ordered by label number", () => {
  // Shuffled, with a gap (S7 dropped), as labels are never renumbered.
  const numbers = Array.from({ length: 150 }, (_, i) => i + 1).filter((n) => n !== 7);
  const shuffled = [...numbers].sort((a, b) => ((a * 7919) % 151) - ((b * 7919) % 151));
  render(<ReferenceList sources={shuffled.map((n) => source(n))} />);

  const items = within(screen.getByRole("region", { name: "References" })).getAllByRole("listitem");
  expect(items).toHaveLength(149);
  expect(items.map((li) => li.id)).toEqual(numbers.map((n) => `ref-S${n}`));
  expect(items[8]).toHaveTextContent("[10]Source 10"); // S10 after S9, not after S1
});

test("only http(s) URLs become links", () => {
  render(<ReferenceList sources={[source(1), source(2, "javascript:alert(1)")]} />);

  expect(screen.getAllByRole("link")).toHaveLength(1);
  expect(screen.getByRole("link")).toHaveAttribute("href", "https://site1.example.test/page");
  expect(screen.getByText(/javascript:alert\(1\)/)).toBeInTheDocument();
});

test("no sources shows a message", () => {
  render(<ReferenceList sources={[]} />);

  expect(screen.getByText("No sources cited.")).toBeInTheDocument();
});
