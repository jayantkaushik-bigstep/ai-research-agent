import { useEffect, useReducer } from "react";

import type { ReportStatus } from "../api/reports";

/*
 * Event types for the report progress stream (plan T19/T20). Hand-written until the SSE contract
 * lands in the OpenAPI schema; keep them in step with `app/events/bus.py`.
 *
 * Wire format, one SSE message per `run_events` row:
 *   id: <run_events.id>   event: status | progress | failure | analysis   data: <JSON payload>
 *
 * The failure event is not named `error`: a server event of that name would also fire the
 * EventSource's own `onerror` handler, which means "the connection dropped".
 */

// Every status, so a payload can be checked at runtime; the Record type keeps it in step with
// `ReportStatus`.
const KNOWN_STATUSES: Record<ReportStatus, true> = {
  queued: true,
  planning: true,
  awaiting_outline: true,
  researching: true,
  awaiting_feedback: true,
  revising: true,
  done: true,
  failed: true,
};

const isReportStatus = (value: unknown): value is ReportStatus =>
  typeof value === "string" && Object.hasOwn(KNOWN_STATUSES, value);

export type RunEvent =
  | { id: number; type: "status"; status: ReportStatus }
  | {
      id: number;
      type: "progress";
      stage: "researching" | "verifying";
      completed: number;
      total: number;
    }
  | { id: number; type: "failure"; message: string }
  // The analysis job's outcome (RP-37); it doesn't change the report's status.
  | { id: number; type: "analysis"; status: "done"; analysisId: string }
  | { id: number; type: "analysis"; status: "failed"; message: string };

export const RUN_EVENT_TYPES = ["status", "progress", "failure", "analysis"] as const;

/** The last analysis job's outcome, with the id of the event that reported it. */
export type AnalysisOutcome =
  | { eventId: number; status: "done"; analysisId: string }
  | { eventId: number; status: "failed"; message: string };

/** The step of the timeline the run is on. `failed` keeps the step it failed in. */
export type Stage = "planning" | "researching" | "verifying" | "ready";

export interface RunState {
  status: ReportStatus | null;
  stage: Stage;
  /** Sections done / in total for the current stage, once a `progress` event says so. */
  completed: number | null;
  total: number | null;
  /** The message of the last `failure` event, while the run is `failed`. */
  error: string | null;
  /** The last `analysis` event. The progress timeline ignores it. */
  analysis: AnalysisOutcome | null;
  lastEventId: number | null;
}

/** `reconnecting`: the stream dropped and is being reopened; `closed`: the run is done. */
export type Connection = "connecting" | "open" | "reconnecting" | "closed";

export const INITIAL_RUN_STATE: RunState = {
  status: null,
  stage: "planning",
  completed: null,
  total: null,
  error: null,
  analysis: null,
  lastEventId: null,
};

const MAX_BACKOFF_MS = 30_000;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const isCount = (value: unknown): value is number =>
  typeof value === "number" && Number.isInteger(value) && value >= 0;

/** Parses one SSE message. Returns null for anything that doesn't match the contract. */
export function parseRunEvent(type: string, data: string, lastEventId: string): RunEvent | null {
  if (!/^\d+$/.test(lastEventId)) return null;
  const id = Number(lastEventId);
  let payload: unknown;
  try {
    payload = JSON.parse(data);
  } catch {
    return null;
  }
  if (!isRecord(payload)) return null;

  switch (type) {
    case "status": {
      const { status } = payload;
      return isReportStatus(status) ? { id, type, status } : null;
    }
    case "progress": {
      const { stage, completed, total } = payload;
      if (stage !== "researching" && stage !== "verifying") return null;
      if (!isCount(completed) || !isCount(total) || completed > total) return null;
      return { id, type, stage, completed, total };
    }
    case "failure": {
      const { message } = payload;
      return typeof message === "string" ? { id, type, message } : null;
    }
    case "analysis": {
      const { status, analysis_id: analysisId, message } = payload;
      if (status === "done" && typeof analysisId === "string" && analysisId)
        return { id, type, status, analysisId };
      if (status === "failed" && typeof message === "string")
        return { id, type, status, message };
      return null;
    }
    default:
      return null;
  }
}

function stageForStatus(status: ReportStatus, current: Stage): Stage {
  switch (status) {
    case "queued":
    case "planning":
    case "awaiting_outline":
      return "planning";
    case "researching":
    case "revising":
      return "researching";
    case "awaiting_feedback":
    case "done":
      return "ready";
    case "failed":
      return current;
  }
}

/**
 * Applies one event. Events at or below the last seen id are ignored: besides replay overlap
 * (which the hook also filters, as it needs the id for reconnecting), this covers a remounted
 * hook (StrictMode, report switch back) whose fresh connection replays events already in state.
 */
export function applyRunEvent(state: RunState, event: RunEvent): RunState {
  if (state.lastEventId !== null && event.id <= state.lastEventId) return state;
  const next = { ...state, lastEventId: event.id };
  switch (event.type) {
    case "status": {
      const stage = stageForStatus(event.status, state.stage);
      const keepCounts = stage === state.stage;
      return {
        ...next,
        status: event.status,
        stage,
        completed: keepCounts ? state.completed : null,
        total: keepCounts ? state.total : null,
        error: event.status === "failed" ? state.error : null,
      };
    }
    case "progress":
      return { ...next, stage: event.stage, completed: event.completed, total: event.total };
    case "failure":
      return { ...next, error: event.message };
    case "analysis":
      return {
        ...next,
        analysis:
          event.status === "done"
            ? { eventId: event.id, status: "done", analysisId: event.analysisId }
            : { eventId: event.id, status: "failed", message: event.message },
      };
  }
}

interface HookState {
  reportId: string;
  run: RunState;
  connection: Connection;
}

type Action =
  | { reportId: string; kind: "event"; event: RunEvent }
  | { reportId: string; kind: "connection"; connection: Connection };

const initialState = (reportId: string): HookState => ({
  reportId,
  run: INITIAL_RUN_STATE,
  connection: "connecting",
});

function reducer(state: HookState, action: Action): HookState {
  // A different report starts from scratch.
  const base = state.reportId === action.reportId ? state : initialState(action.reportId);
  if (action.kind === "connection") {
    return base.connection === action.connection
      ? base
      : { ...base, connection: action.connection };
  }
  const run = applyRunEvent(base.run, action.event);
  return run === base.run ? base : { ...base, run };
}

/**
 * Follows a report's progress over SSE (`GET /api/reports/{id}/events`). The server replays
 * missed events, so the first connection rebuilds the whole state. If the stream drops and the
 * browser gives up, it reopens with `?last_event_id=` and exponential backoff (1 s → 30 s).
 * The stream is closed on unmount and, unless `closeWhenDone` is false, once the report is
 * `done`. The analysis panel keeps it open: an analysis of a finished report reports there too.
 */
export function useRunEvents(
  reportId: string,
  { closeWhenDone = true }: { closeWhenDone?: boolean } = {},
): { run: RunState; connection: Connection } {
  const [state, dispatch] = useReducer(reducer, reportId, initialState);

  useEffect(() => {
    const base = `/api/reports/${encodeURIComponent(reportId)}/events`;
    let source: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let lastId: number | null = null;
    let attempt = 0;
    let finished = false;

    const setConnection = (connection: Connection) =>
      dispatch({ reportId, kind: "connection", connection });

    const close = () => {
      finished = true;
      clearTimeout(timer);
      source?.close();
    };

    const onMessage = (message: Event) => {
      const { type, data, lastEventId } = message as MessageEvent<unknown>;
      if (typeof data !== "string") return;
      const event = parseRunEvent(type, data, lastEventId);
      if (!event || (lastId !== null && event.id <= lastId)) return;
      lastId = event.id;
      dispatch({ reportId, kind: "event", event });
      if (closeWhenDone && event.type === "status" && event.status === "done") {
        close();
        setConnection("closed");
      }
    };

    const connect = () => {
      const url = lastId === null ? base : `${base}?last_event_id=${lastId}`;
      const es = new EventSource(url);
      source = es;
      for (const type of RUN_EVENT_TYPES) es.addEventListener(type, onMessage);
      es.onopen = () => {
        attempt = 0;
        setConnection("open");
      };
      es.onerror = (event) => {
        // A server event named `error` lands here too; only plain Events mean a dropped connection.
        if (finished || event instanceof MessageEvent) return;
        setConnection("reconnecting");
        // CONNECTING: the browser is retrying itself and sends Last-Event-ID; leave it alone.
        if (es.readyState !== EventSource.CLOSED) return;
        es.close();
        const delay = Math.min(1000 * 2 ** attempt, MAX_BACKOFF_MS);
        attempt += 1;
        timer = setTimeout(connect, delay);
      };
    };

    connect();
    return close;
  }, [reportId, closeWhenDone]);

  const current = state.reportId === reportId ? state : initialState(reportId);
  return { run: current.run, connection: current.connection };
}
