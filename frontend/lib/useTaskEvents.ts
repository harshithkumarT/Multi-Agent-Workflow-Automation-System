"use client";

import { useEffect, useRef, useState } from "react";
import { API_BASE } from "./api";
import { TASK_EVENT_TYPES, TERMINAL_EVENT_TYPES, type TaskEvent } from "./types";

// EventSource retries a dropped connection by itself (sending Last-Event-ID), but gives
// up for good on an HTTP error such as a 502 from the proxy. Those get a few more tries.
const MAX_REOPENS = 5;
const REOPEN_BASE_MS = 1000;

interface Cursor {
  taskId: string;
  seen: Set<number>;
  lastId: number;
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
 * duplicates. The stream is closed once a terminal event arrives.
 */
export function useTaskEvents(taskId: string): { events: TaskEvent[]; connected: boolean } {
  const [log, setLog] = useState<{ taskId: string; events: TaskEvent[] }>({
    taskId,
    events: [],
  });
  const [connected, setConnected] = useState(false);
  // Survives the effect re-running (a hidden route becoming visible again), so a new
  // connection resumes after the last event instead of replaying everything.
  const cursorRef = useRef<Cursor | null>(null);

  useEffect(() => {
    let cursor = cursorRef.current;
    if (!cursor || cursor.taskId !== taskId) {
      cursor = { taskId, seen: new Set(), lastId: 0, ended: false };
      cursorRef.current = cursor;
    }
    const state = cursor;
    if (state.ended) return;

    let source: EventSource | null = null;
    let reopenTimer: ReturnType<typeof setTimeout> | undefined;
    let reopens = 0;
    let disposed = false;

    const onEvent = (message: MessageEvent<string>) => {
      const event = parse(message.data);
      if (!event || state.seen.has(event.id)) return;
      state.seen.add(event.id);
      state.lastId = Math.max(state.lastId, event.id);
      setLog((prev) =>
        prev.taskId === taskId
          ? { taskId, events: insertInOrder(prev.events, event) }
          : { taskId, events: [event] },
      );
      if (TERMINAL_EVENT_TYPES.includes(event.type)) {
        state.ended = true;
        source?.close();
        setConnected(false);
      }
    };

    const open = () => {
      // Last-Event-ID covers the browser's own reconnects; `after` covers a new EventSource.
      const after = state.lastId > 0 ? `?after=${state.lastId}` : "";
      const es = new EventSource(
        `${API_BASE}/tasks/${encodeURIComponent(taskId)}/events${after}`,
        { withCredentials: true },
      );
      source = es;
      for (const type of TASK_EVENT_TYPES) es.addEventListener(type, onEvent);
      es.onopen = () => {
        reopens = 0;
        setConnected(true);
      };
      es.onerror = () => {
        setConnected(false);
        // CONNECTING: the browser is already retrying. CLOSED: it has given up, which
        // after the final event (HTTP 204) is the normal end and needs nothing more.
        if (es.readyState !== EventSource.CLOSED || state.ended || disposed) return;
        es.close();
        if (reopens >= MAX_REOPENS) return;
        const delay = REOPEN_BASE_MS * 2 ** reopens;
        reopens += 1;
        reopenTimer = setTimeout(() => {
          if (!disposed && !state.ended) open();
        }, delay);
      };
    };

    open();
    return () => {
      disposed = true;
      clearTimeout(reopenTimer);
      source?.close();
      setConnected(false);
    };
  }, [taskId]);

  return { events: log.taskId === taskId ? log.events : NO_EVENTS, connected };
}
