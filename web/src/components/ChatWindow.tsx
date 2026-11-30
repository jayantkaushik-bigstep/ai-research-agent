import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { type FormEvent, useEffect, useRef, useState } from "react";
import Markdown from "react-markdown";

import {
  ChatError,
  type ChatMessage,
  NOT_IN_REPORT_TEXT,
  askQuestion,
  useCreateChatMutation,
  useIngestReportMutation,
} from "../api/chat";
import { errorMessage, formatResetTime, quotaResetAt } from "../api/errors";
import { useGetReportQuery } from "../api/reports";
import { CitationChip } from "./CitationChip";
import { ALLOWED_ELEMENTS, remarkDropDefinitions } from "./markdown";

/** How often the report is re-read while ingest runs on the worker. */
const INGEST_POLL_MS = 2000;

// Answers are LLM output (Contract 4): no raw HTML, links or images, as in the report view.
// `sup`/`mark` exist only for report citation markers, which answers don't use: an answer's
// only links are its citation chips, built from the final `citations` event.
const ANSWER_ELEMENTS = ALLOWED_ELEMENTS.filter((tag) => tag !== "sup" && tag !== "mark");

type Turn = Omit<ChatMessage, "created_at"> & { pending: boolean };

interface ShownError {
  message: string;
  resetAt: string | null;
}

/**
 * Chat with a report (T43). Until the report is in the knowledge base it offers to prepare it;
 * then questions stream their answers in, each ending with citation chips (section + source) or
 * a distinct "Not in the report" note.
 */
export function ChatWindow({ reportId }: { reportId: string }) {
  const { currentData: report, error } = useGetReportQuery(reportId);
  return (
    <Box component="section" aria-labelledby="chat-heading" sx={{ mt: 4 }}>
      <Typography id="chat-heading" variant="h5" component="h2" gutterBottom>
        Ask about this report
      </Typography>
      {!report ? (
        error ? (
          <Alert severity="error">{errorMessage(error)}</Alert>
        ) : (
          <CircularProgress size={24} aria-label="Loading chat" />
        )
      ) : report.kb_ingested ? (
        <Conversation reportId={reportId} />
      ) : (
        <IngestPanel reportId={reportId} />
      )}
    </Box>
  );
}

/** Starts ingest and polls the report until `kb_ingested`; then the conversation replaces it. */
function IngestPanel({ reportId }: { reportId: string }) {
  const [ingest, { isLoading, isSuccess, error }] = useIngestReportMutation();
  useGetReportQuery(reportId, { pollingInterval: isSuccess ? INGEST_POLL_MS : 0 });
  const preparing = isLoading || isSuccess;

  return (
    <Stack spacing={1.5} alignItems="flex-start">
      <Typography color="text.secondary">
        To ask questions, first prepare the report for search. Answers come only from this report.
      </Typography>
      <Button variant="contained" onClick={() => ingest(reportId)} disabled={preparing}>
        Prepare for questions
      </Button>
      {preparing && (
        <Stack direction="row" spacing={1} alignItems="center" role="status">
          <CircularProgress size={16} aria-hidden />
          <Typography variant="body2">Preparing the report for questions…</Typography>
        </Stack>
      )}
      {error && <Alert severity="error">{errorMessage(error)}</Alert>}
    </Stack>
  );
}

function Conversation({ reportId }: { reportId: string }) {
  const [createChat] = useCreateChatMutation();
  const [chatId, setChatId] = useState<string | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [shownError, setShownError] = useState<ShownError | null>(null);
  const nextId = useRef(0);
  const abort = useRef<AbortController | null>(null);

  // Leaving the page stops the stream.
  useEffect(() => () => abort.current?.abort(), []);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    const content = question.trim();
    if (!content || busy) return;

    const userId = `local-${nextId.current++}`;
    const answerId = `local-${nextId.current++}`;
    const updateAnswer = (change: (turn: Turn) => Partial<Turn>) =>
      setTurns((prev) => prev.map((t) => (t.id === answerId ? { ...t, ...change(t) } : t)));

    setBusy(true);
    setShownError(null);
    setQuestion("");
    setTurns((prev) => [
      ...prev,
      { id: userId, role: "user", content, citations: [], not_found: false, pending: false },
      {
        id: answerId,
        role: "assistant",
        content: "",
        citations: [],
        not_found: false,
        pending: true,
      },
    ]);

    const controller = new AbortController();
    abort.current = controller;
    try {
      // One chat session per window, created with the first question.
      let id = chatId;
      if (!id) {
        id = (await createChat(reportId).unwrap()).id;
        setChatId(id);
      }
      const final = await askQuestion(id, content, {
        signal: controller.signal,
        onToken: (text) => updateAnswer((t) => ({ content: t.content + text })),
      });
      updateAnswer((t) => ({
        // Not-found answers carry no citations, whatever the event says.
        citations: final.not_found ? [] : final.citations,
        not_found: final.not_found,
        content: final.not_found && !t.content.trim() ? NOT_IN_REPORT_TEXT : t.content,
        pending: false,
      }));
    } catch (error) {
      if (controller.signal.aborted) return;
      // Drop the failed exchange and give the question back, so it can be asked again.
      setTurns((prev) => prev.filter((t) => t.id !== userId && t.id !== answerId));
      setQuestion(content);
      setShownError(toShownError(error));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return (
    <Stack spacing={2}>
      <Typography variant="body2" color="text.secondary">
        Ready for questions. Answers come only from this report and cite its sources.
      </Typography>

      {turns.length > 0 && (
        <Stack role="log" aria-label="Conversation" aria-busy={busy} spacing={1.5}>
          {turns.map((turn) => (
            <TurnView key={turn.id} turn={turn} />
          ))}
        </Stack>
      )}

      {shownError &&
        (shownError.resetAt ? (
          <Alert severity="warning">
            You've used today's question limit. You can ask again after{" "}
            {formatResetTime(shownError.resetAt)}.
          </Alert>
        ) : (
          <Alert severity="error">{shownError.message}</Alert>
        ))}

      <Stack
        component="form"
        direction="row"
        spacing={1}
        alignItems="flex-start"
        onSubmit={onSubmit}
      >
        <TextField
          label="Your question"
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          disabled={busy}
          fullWidth
          size="small"
          autoComplete="off"
        />
        <Button type="submit" variant="contained" disabled={busy || !question.trim()}>
          Ask
        </Button>
      </Stack>
    </Stack>
  );
}

function TurnView({ turn }: { turn: Turn }) {
  if (turn.role === "user") {
    return (
      <Paper variant="outlined" sx={{ p: 1.5, alignSelf: "flex-end", bgcolor: "action.hover" }}>
        <Typography variant="caption" color="text.secondary" component="p">
          You asked
        </Typography>
        <Typography sx={{ whiteSpace: "pre-wrap" }}>{turn.content}</Typography>
      </Paper>
    );
  }

  if (turn.not_found) {
    return (
      <Alert severity="info" variant="outlined" role="note" data-testid="not-in-report">
        <AlertTitle>Not in the report</AlertTitle>
        <AnswerText content={turn.content} />
      </Alert>
    );
  }

  return (
    <Paper variant="outlined" sx={{ p: 1.5 }} data-testid="answer">
      <Typography variant="caption" color="text.secondary" component="p">
        Answer
      </Typography>
      {turn.content && <AnswerText content={turn.content} />}
      {turn.pending && (
        <Stack direction="row" spacing={1} alignItems="center" role="status">
          <CircularProgress size={14} aria-hidden />
          <Typography variant="body2" color="text.secondary">
            Answering…
          </Typography>
        </Stack>
      )}
      {turn.citations.length > 0 && (
        <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mt: 1 }}>
          <Typography variant="body2" color="text.secondary" component="span">
            Sources:
          </Typography>
          {turn.citations.map((citation) => (
            <CitationChip
              key={`${citation.section_id}:${citation.source_label}`}
              citation={citation}
            />
          ))}
        </Stack>
      )}
    </Paper>
  );
}

function AnswerText({ content }: { content: string }) {
  return (
    <Typography component="div" sx={{ "& p": { my: 0.5 }, "& pre": { overflowX: "auto" } }}>
      <Markdown
        skipHtml
        allowedElements={ANSWER_ELEMENTS}
        unwrapDisallowed
        remarkPlugins={[remarkDropDefinitions]}
      >
        {content}
      </Markdown>
    </Typography>
  );
}

function toShownError(error: unknown): ShownError {
  if (error instanceof ChatError) {
    return { message: error.message, resetAt: error.status === 429 ? error.resetAt : null };
  }
  // RTK Query errors, from creating the chat session.
  const rtkError = error as Parameters<typeof errorMessage>[0];
  return {
    message: errorMessage(rtkError) || "Something went wrong.",
    resetAt: quotaResetAt(rtkError),
  };
}
