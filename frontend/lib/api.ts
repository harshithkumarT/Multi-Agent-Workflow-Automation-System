// Client for the AgentFlow API. Every call goes to the same-origin /api/* path,
// which next.config.ts rewrites to the API, so the httpOnly auth cookie is first-party.

import type {
  ApprovalOut,
  ApprovalPage,
  ApprovalStatus,
  DecisionRequest,
  TaskCreate,
  TaskDetail,
  TaskOut,
  TaskPage,
  User,
} from "./types";

export const API_BASE = "/api";

/** The signed-out pages: no app top bar, no redirect on a 401, never a place to return to. */
const PUBLIC_PAGES = ["/", "/login", "/register", "/forgot-password", "/reset-password"];

export function isPublicPage(pathname: string): boolean {
  return PUBLIC_PAGES.includes(pathname.replace(/(.)\/+$/, "$1"));
}

const STATUS_MESSAGES: Record<number, string> = {
  0: "Could not reach the server. Check your connection and try again.",
  401: "Your session has ended. Sign in again.",
  404: "Not found.",
  409: "This conflicts with the current state. Refresh and try again.",
  422: "Check the highlighted fields.",
  429: "Too many attempts. Wait a moment and try again.",
  503: "The service is temporarily unavailable. Try again shortly.",
};

export class ApiError extends Error {
  readonly status: number;
  /** Field-level messages from a 422, keyed by field name. */
  readonly fields?: Record<string, string>;

  constructor(status: number, message: string, fields?: Record<string, string>) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.fields = fields;
  }
}

interface ValidationIssue {
  loc?: (string | number)[];
  msg?: string;
}

function cleanMessage(msg: string): string {
  const text = msg.replace(/^Value error,\s*/i, "").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function errorFrom(status: number, body: unknown): ApiError {
  const fallback = STATUS_MESSAGES[status] ?? `Request failed (${status}).`;
  const detail = (body as { detail?: unknown } | null)?.detail;

  if (typeof detail === "string" && detail) {
    return new ApiError(status, detail);
  }
  if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc: ["body", "email"], msg: "..."}].
    const fields: Record<string, string> = {};
    const loose: string[] = [];
    for (const issue of detail as ValidationIssue[]) {
      const msg = cleanMessage(issue.msg ?? "Invalid value");
      const field = issue.loc?.[issue.loc.length - 1];
      if (typeof field === "string" && field !== "body") {
        fields[field] ??= msg;
      } else {
        loose.push(msg);
      }
    }
    return new ApiError(status, loose[0] ?? fallback, fields);
  }
  return new ApiError(status, fallback);
}

type UnauthorizedHandler = () => void;
let unauthorizedHandler: UnauthorizedHandler | null = null;

/**
 * Sets what happens when a request outside the public pages gets a 401: the root layout
 * registers a client-side navigation to /login. Returns a function that unregisters it.
 */
export function onUnauthorized(handler: UnauthorizedHandler): () => void {
  unauthorizedHandler = handler;
  return () => {
    if (unauthorizedHandler === handler) unauthorizedHandler = null;
  };
}

function onPublicPage(): boolean {
  return typeof window !== "undefined" && isPublicPage(window.location.pathname);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (typeof init.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  headers.set("Accept", "application/json");

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers,
      credentials: "include",
      cache: "no-store",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, STATUS_MESSAGES[0]);
  }

  if (response.status === 204) return undefined as T;

  const text = await response.text();
  let body: unknown = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = null;
    }
  }

  if (!response.ok) {
    if (response.status === 401 && !onPublicPage()) {
      unauthorizedHandler?.();
    }
    throw errorFrom(response.status, body);
  }
  return body as T;
}

function json(method: string, data: unknown, init: RequestInit = {}): RequestInit {
  return { ...init, method, body: JSON.stringify(data) };
}

function query(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

export interface ListParams {
  cursor?: string | null;
  limit?: number;
}

export const api = {
  request,

  register: (email: string, password: string) =>
    request<User>("/auth/register", json("POST", { email, password })),

  login: (email: string, password: string) =>
    request<User>("/auth/login", json("POST", { email, password })),

  logout: () => request<void>("/auth/logout", { method: "POST" }),

  /** Succeeds whether or not the address has an account. */
  forgotPassword: (email: string) =>
    request<{ detail: string }>("/auth/password/forgot", json("POST", { email })),

  resetPassword: (token: string, newPassword: string) =>
    request<void>("/auth/password/reset", json("POST", { token, new_password: newPassword })),

  changePassword: (currentPassword: string, newPassword: string) =>
    request<void>(
      "/auth/password/change",
      json("POST", { current_password: currentPassword, new_password: newPassword }),
    ),

  me: (init?: RequestInit) => request<User>("/auth/me", init),

  /** The key makes a retried submission return the task the first one created. */
  createTask: (body: TaskCreate, idempotencyKey?: string) =>
    request<TaskOut>(
      "/tasks",
      json("POST", body, idempotencyKey ? { headers: { "Idempotency-Key": idempotencyKey } } : {}),
    ),

  listTasks: ({ cursor, limit }: ListParams = {}, init?: RequestInit) =>
    request<TaskPage>(`/tasks${query({ cursor, limit })}`, init),

  getTask: (id: string, init?: RequestInit) =>
    request<TaskDetail>(`/tasks/${encodeURIComponent(id)}`, init),

  cancelTask: (id: string) =>
    request<TaskOut>(`/tasks/${encodeURIComponent(id)}/cancel`, { method: "POST" }),

  listApprovals: (
    { cursor, limit, status }: ListParams & { status?: ApprovalStatus } = {},
    init?: RequestInit,
  ) => request<ApprovalPage>(`/approvals${query({ cursor, limit, status })}`, init),

  decideApproval: (id: string, body: DecisionRequest) =>
    request<ApprovalOut>(`/approvals/${encodeURIComponent(id)}/decision`, json("POST", body)),
};

/** The message to show for any error thrown by an api call. */
export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return "Something went wrong. Try again.";
}

/** Fired on window after anything that may change the pending-approval count. */
export const APPROVALS_CHANGED = "agentflow:approvals-changed";

export function notifyApprovalsChanged(): void {
  if (typeof window !== "undefined") window.dispatchEvent(new Event(APPROVALS_CHANGED));
}

/**
 * Splits an error into the field messages a form renders and a form-level message.
 * Any message for a field the form does not show (or with no field) goes form-level.
 */
export function formErrors(
  error: unknown,
  knownFields: readonly string[],
): { fields: Record<string, string>; formError: string | null } {
  if (!(error instanceof ApiError)) return { fields: {}, formError: errorMessage(error) };
  const fields: Record<string, string> = {};
  const other: string[] = [];
  for (const [name, message] of Object.entries(error.fields ?? {})) {
    if (knownFields.includes(name)) fields[name] = message;
    else other.push(message);
  }
  const rendered = Object.keys(fields).length > 0;
  const formError = other[0] ?? (rendered ? null : error.message);
  return { fields, formError };
}

const DEFAULT_AFTER_LOGIN = "/tasks";

const NEXT_BASE = "http://placeholder.invalid";

/**
 * Where to go after logging in: `next` if it is a same-origin path ("/tasks/1"),
 * otherwise the task list. The path is resolved as a browser would, so dot segments
 * ("/a/..//host", "/%2e//host") cannot turn it into "//host", another origin; a raw
 * backslash or control character (read as "/" or dropped by browsers) is refused too.
 * Returns the resolved path, never the raw input.
 */
export function safeNextPath(next: string | null | undefined): string {
  if (!next || !next.startsWith("/") || /[\u0000-\u001f\u007f\\]/.test(next)) {
    return DEFAULT_AFTER_LOGIN;
  }
  let url: URL;
  try {
    url = new URL(next, NEXT_BASE);
  } catch {
    return DEFAULT_AFTER_LOGIN;
  }
  const { origin, pathname, search, hash } = url;
  if (origin !== NEXT_BASE || pathname.startsWith("//") || pathname.includes("\\")) {
    return DEFAULT_AFTER_LOGIN;
  }
  if (isPublicPage(pathname)) return DEFAULT_AFTER_LOGIN;
  return `${pathname}${search}${hash}`;
}

/** The login page URL that returns to `path` afterwards. */
export function loginUrl(path: string): string {
  const next = safeNextPath(path);
  return next === DEFAULT_AFTER_LOGIN ? "/login" : `/login?next=${encodeURIComponent(next)}`;
}
