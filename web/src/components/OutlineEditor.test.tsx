import { fireEvent, render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import { type OutlineDraft, OutlineEditor } from "./OutlineEditor";

function makeOutline(count: number): OutlineDraft {
  return {
    sections: Array.from({ length: count }, (_, i) => ({
      id: `s${i + 1}`,
      title: `Title ${i + 1}`,
      subtopics: [`Sub ${i + 1}a`, `Sub ${i + 1}b`],
      queries: [`query ${i + 1}a`, `query ${i + 1}b`],
    })),
  };
}

function setup(count: number) {
  const onApprove = vi.fn();
  render(<OutlineEditor outline={makeOutline(count)} onApprove={onApprove} />);
  const approve = screen.getByRole("button", { name: "Approve outline" });
  return { onApprove, approve };
}

const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

test("approving an unchanged outline sends it back in the schema shape", () => {
  const { onApprove, approve } = setup(2);
  expect(screen.getByLabelText("Section 1 title")).toHaveValue("Title 1");
  expect(screen.getByLabelText("Section 1 subtopics")).toHaveValue("Sub 1a\nSub 1b");

  fireEvent.click(approve);

  // Exact equality: no extra keys, ids and queries untouched.
  expect(onApprove).toHaveBeenCalledWith(makeOutline(2));
});

test("edits are trimmed and blank subtopic lines dropped", () => {
  const { onApprove, approve } = setup(1);
  type("Section 1 title", "  New title  ");
  type("Section 1 subtopics", " First \n\n   \nSecond");

  fireEvent.click(approve);

  expect(onApprove).toHaveBeenCalledWith({
    sections: [
      { id: "s1", title: "New title", subtopics: ["First", "Second"], queries: ["query 1a", "query 1b"] },
    ],
  });
});

test("empty or whitespace-only titles block approval with a visible reason", () => {
  const { onApprove, approve } = setup(2);
  type("Section 2 title", "   ");

  expect(approve).toBeDisabled();
  expect(screen.getByRole("alert")).toHaveTextContent("Every section needs a title.");
  fireEvent.click(approve);
  expect(onApprove).not.toHaveBeenCalled();

  type("Section 2 title", "Fixed");
  expect(approve).toBeEnabled();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("sections reorder with their ids, and the ends cannot move further", () => {
  const { onApprove, approve } = setup(3);
  expect(screen.getByRole("button", { name: "Move section 1 up" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Move section 3 down" })).toBeDisabled();

  fireEvent.click(screen.getByRole("button", { name: "Move section 3 up" }));
  fireEvent.click(screen.getByRole("button", { name: "Move section 1 down" }));
  fireEvent.click(approve);

  const ids = onApprove.mock.calls[0][0].sections.map((s: { id: string }) => s.id);
  expect(ids).toEqual(["s3", "s1", "s2"]);
  expect(onApprove.mock.calls[0][0].sections[0]).toEqual(makeOutline(3).sections[2]);
});

test("removing sections stops at one", () => {
  const { onApprove, approve } = setup(2);
  fireEvent.click(screen.getByRole("button", { name: "Remove section 1" }));

  expect(screen.queryByLabelText("Section 2 title")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Remove section 1" })).toBeDisabled();
  fireEvent.click(approve);
  expect(onApprove).toHaveBeenCalledWith({ sections: [makeOutline(2).sections[1]] });
});

test("an added section gets a fresh id and no queries, and adding stops at eight", () => {
  vi.spyOn(crypto, "randomUUID").mockReturnValue("00000000-0000-4000-8000-000000000000");
  const { onApprove, approve } = setup(7);
  const add = screen.getByRole("button", { name: "Add section" });

  fireEvent.click(add);

  expect(add).toBeDisabled();
  expect(screen.getByText("8 of 8 sections")).toBeInTheDocument();
  // The new section starts untitled, so approval waits for a title.
  expect(approve).toBeDisabled();
  type("Section 8 title", "Added");
  type("Section 8 subtopics", "Only one");
  fireEvent.click(approve);

  expect(onApprove.mock.calls[0][0].sections[7]).toEqual({
    id: "00000000-0000-4000-8000-000000000000",
    title: "Added",
    subtopics: ["Only one"],
    queries: [],
  });
  vi.restoreAllMocks();
});

test("Approve is locked while disabled, even for a valid outline", () => {
  const onApprove = vi.fn();
  render(<OutlineEditor outline={makeOutline(2)} onApprove={onApprove} disabled />);

  const approve = screen.getByRole("button", { name: "Approve outline" });
  expect(approve).toBeDisabled();
  fireEvent.click(approve);
  expect(onApprove).not.toHaveBeenCalled();
});
