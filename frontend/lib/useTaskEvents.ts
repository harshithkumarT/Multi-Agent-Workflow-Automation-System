"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, API_BASE, ApiError } from "./api";
import { TASK_EVENT_TYPES, TERMINAL_EVENT_TYPES, type TaskEvent } from "./types";

// EventSource retries a dropped connection by itself (sending Last-Event-ID) but gives
// up for good on an HTTP error: an expired session's 401, or a 502 while the API
// restarts. Then this hook checks the session and keeps reopening, backing off.
const REOPEN_BASE_MS = 1000;
const REOPEN_MAX_MS = 30_000;

/** connecting: first attempt, not yet open. live: events arrive as they happen.
 * reconnecting: the connection dropped and is being retried.
 * stopped: nothing more will come (the task ended, the stream is off, or the session ended). */
export type Connection = "connecting" | "live" | "reconnecting" | "stopped";

interface Cursor {
  taskId: string;
  seen: Set<number>;
  lastId: number;
  ended: boolean;
}

interface Log {
  taskId: string;
  events: TaskEvent[];
  ended: boolean;
}

const NO_EVENTS: TaskEvent[] = [];

function parse(data: string): TaskEvent | null {
  try {
    const event = JSON.parse(data) as TaskEvent;
    return typeof event.id === "number" && typeof event.type === "string" ? event : null;
  } catch {
    return null;
  }
}

function insertInOrder(events: TaskEvent[], event: TaskEvent): TaskEvent[] {
  const last = events[events.length - 1];
  if (!last || last.id < event.id) return [...events, event];
  const next = [...events, event];
  next.sort((a, b) => a.id - b.id);
  return next;
}

/**
 * The task's events, replayed from the start and then live, in id order and without
 * duplicates. The stream closes once a terminal event arrives. Pass `enabled: false`
 * to keep it closed (for a task that does not exist).
 */
export function useTaskEvents(
  taskId: string,
  { enabled = true }: { enabled?: boolean } = {},
): { events: TaskEvent[]; connected: boolean; connection: Connection; retry: () => void } {
  const [log, setLog] = useState<Log>({ taskId, events: [], ended: false });
  const [state, setState] = useState<{ taskId: string; connection: Connection }>({
    taskId,
    connection: "connecting",
  });
  // Survives the effect re-running (a hidden route becoming visible again), so a new
  // connection resumes after the last event instead of replaying everything.
  const cursorRef = useRef<Cursor | null>(null);
  const reconnectRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    let cursor = cursorRef.current;
    if (!cursor || cursor.taskId !== taskId) {
      cursor = { taskId, seen: new Set(), lastId: 0, ended: false };
      cursorRef.current = cursor;
    }
    const position = cursor;
    if (!enabled || position.ended) return;

    let source: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    let disposed = false;
    const setConnection = (connection: Connection) => setState({ taskId, connection });
    const active = () => !disposed && !position.ended;

    const onEvent = (message: MessageEvent<string>) => {
      const event = parse(message.data);
      if (!event || position.seen.has(event.id)) return;
      position.seen.add(event.id);
      position.lastId = Math.max(position.lastId, event.id);
      const terminal = TERMINAL_EVENT_TYPES.includes(event.type);
      if (terminal) position.ended = true;
      setLog((prev) =>
        prev.taskId === taskId
          ? { taskId, events: insertInOrder(prev.events, event), ended: prev.ended || terminal }
          : { taskId, events: [event], ended: terminal },
      );
      if (terminal) {
        source?.close();
        source = null;
        setConnection("stopped");
      }
    };

    const scheduleReopen = () => {
      // A stream opened meanwhile (by `online`, visibility or Retry now) is left alone:
      // reopening would tear down a healthy connection.
      if (source && source.readyState !== EventSource.CLOSED) return;
      const delay = Math.min(REOPEN_MAX_MS, REOPEN_BASE_MS * 2 ** failures);
      failures += 1;
      clearTimeout(timer);
      timer = setTimeout(open, delay);
    };

    const onClosed = () => {
      // The browser has given up. A 401 here means the session ended: api.me() gets the
      // same 401 and its handler sends the user to log in.
      api.me().then(
        () => {
          if (active()) scheduleReopen();
        },
        (error) => {
          if (!active()) return;
          if (error instanceof ApiError && error.status === 401) setConnection("stopped");
          else scheduleReopen();
        },
      );
    };

    function open() {
      clearTimeout(timer);
      if (!active()) return;
      source?.close();
      // Last-Event-ID covers the browser's own reconnects; `after` covers a new EventSource.
      const after = position.lastId > 0 ? `?after=${position.lastId}` : "";
      const es = new EventSource(
        `${API_BASE}/tasks/${encodeURIComponent(taskId)}/events${after}`,
        { withCredentials: true },
      );
      source = es;
      for (const type of TASK_EVENT_TYPES) es.addEventListener(type, onEvent);
      es.onopen = () => {
        failures = 0;
        setConnection("live");
      };
      es.onerror = () => {
        if (!active() || source !== es) return;
        setConnection("reconnecting");
        // CONNECTING: the browser is already retrying with Last-Event-ID.
        if (es.readyState !== EventSource.CLOSED) return;
        es.close();
        source = null;
        onClosed();
      };
    }

    // Reconnect at once when there is reason to think it will work now.
    const reconnectNow = () => {
      if (!active()) return;
      if (source && source.readyState === EventSource.OPEN) return;
      failures = 0;
      open();
    };
    const onVisible = () => {
      if (document.visibilityState === "visible") reconnectNow();
    };
    reconnectRef.current = reconnectNow;
    window.addEventListener("online", reconnectNow);
    document.addEventListener("visibilitychange", onVisible);

    open();
    return () => {
      disposed = true;
      clearTimeout(timer);
      source?.close();
      window.removeEventListener("online", reconnectNow);
      document.removeEventListener("visibilitychange", onVisible);
      if (reconnectRef.current === reconnectNow) reconnectRef.current = null;
      setState({ taskId, connection: "connecting" });
    };
  }, [taskId, enabled]);

  const retry = useCallback(() => reconnectRef.current?.(), []);

  const current = log.taskId === taskId ? log : null;
  let connection: Connection =
    state.taskId === taskId ? state.connection : "connecting";
  if (!enabled || current?.ended) connection = "stopped";
  return {
    events: current?.events ?? NO_EVENTS,
    connected: connection === "live",
    connection,
    retry,
  };
}
