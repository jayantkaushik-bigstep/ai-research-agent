import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useState } from "react";

// Mirrors the backend `Outline` (backend/app/agents/research/state.py). Switch to the generated
// type in src/api/types.ts once RP-21 adds the `POST /api/reports/{id}/outline` schema.
export interface OutlineSectionDraft {
  id: string;
  title: string;
  subtopics: string[];
  queries: string[];
}

export interface OutlineDraft {
  sections: OutlineSectionDraft[];
}

const MIN_SECTIONS = 1;
const MAX_SECTIONS = 8;

// Subtopics are edited as one text box, one subtopic per line.
type EditableSection = Omit<OutlineSectionDraft, "subtopics"> & { subtopicsText: string };

interface OutlineEditorProps {
  outline: OutlineDraft;
  onApprove: (outline: OutlineDraft) => void;
}

/**
 * Lets the user edit the planned outline before research starts, then approve it.
 *
 * Section ids stay with their section through edits and reorders, so the backend can match
 * sections. Queries of existing sections are sent back unchanged; an added section has no
 * queries, and the backend plans them on resume.
 */
export function OutlineEditor({ outline, onApprove }: OutlineEditorProps) {
  const [sections, setSections] = useState<EditableSection[]>(() =>
    outline.sections.map(({ subtopics, ...rest }) => ({
      ...rest,
      subtopicsText: subtopics.join("\n"),
    })),
  );

  const update = (index: number, change: Partial<EditableSection>) =>
    setSections((prev) => prev.map((s, i) => (i === index ? { ...s, ...change } : s)));

  const move = (index: number, offset: number) =>
    setSections((prev) => {
      const next = [...prev];
      [next[index], next[index + offset]] = [next[index + offset], next[index]];
      return next;
    });

  const remove = (index: number) => setSections((prev) => prev.filter((_, i) => i !== index));

  const add = () =>
    setSections((prev) => [
      ...prev,
      { id: crypto.randomUUID(), title: "", subtopicsText: "", queries: [] },
    ]);

  const problem =
    sections.length < MIN_SECTIONS
      ? "Add at least one section."
      : sections.length > MAX_SECTIONS
        ? `Keep at most ${MAX_SECTIONS} sections.`
        : sections.some((s) => !s.title.trim())
          ? "Every section needs a title."
          : null;

  const approve = () =>
    onApprove({
      sections: sections.map(({ id, title, subtopicsText, queries }) => ({
        id,
        title: title.trim(),
        subtopics: subtopicsText
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean),
        queries,
      })),
    });

  return (
    <Stack spacing={2}>
      {sections.map((section, index) => {
        const n = index + 1;
        return (
          <Paper key={section.id} variant="outlined" sx={{ p: 2 }}>
            <Stack spacing={2}>
              <Typography variant="subtitle2" component="h3">
                Section {n}
              </Typography>
              <TextField
                label={`Section ${n} title`}
                value={section.title}
                onChange={(e) => update(index, { title: e.target.value })}
                error={!section.title.trim()}
                helperText={section.title.trim() ? undefined : "A title is required."}
                fullWidth
              />
              <TextField
                label={`Section ${n} subtopics`}
                value={section.subtopicsText}
                onChange={(e) => update(index, { subtopicsText: e.target.value })}
                helperText="One subtopic per line."
                multiline
                minRows={2}
                fullWidth
              />
              <Stack direction="row" spacing={1}>
                <Button
                  aria-label={`Move section ${n} up`}
                  disabled={index === 0}
                  onClick={() => move(index, -1)}
                >
                  Move up
                </Button>
                <Button
                  aria-label={`Move section ${n} down`}
                  disabled={index === sections.length - 1}
                  onClick={() => move(index, 1)}
                >
                  Move down
                </Button>
                <Button
                  aria-label={`Remove section ${n}`}
                  color="error"
                  disabled={sections.length <= MIN_SECTIONS}
                  onClick={() => remove(index)}
                >
                  Remove
                </Button>
              </Stack>
            </Stack>
          </Paper>
        );
      })}
      <Stack direction="row" spacing={2} alignItems="center">
        <Button variant="outlined" disabled={sections.length >= MAX_SECTIONS} onClick={add}>
          Add section
        </Button>
        <Typography variant="body2" color="text.secondary">
          {sections.length} of {MAX_SECTIONS} sections
        </Typography>
      </Stack>
      {problem && <Alert severity="warning">{problem}</Alert>}
      <Button variant="contained" disabled={problem !== null} onClick={approve}>
        Approve outline
      </Button>
    </Stack>
  );
}
