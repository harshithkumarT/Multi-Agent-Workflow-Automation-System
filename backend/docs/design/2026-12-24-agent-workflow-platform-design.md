# Multi-Agent Workflow Automation System: Design

Date: 2026-12-24
Status: approved in conversation (user replied "continue" to the proposed design)

## Intent

A user submits a multi-step request such as "Research AI agent frameworks, compare
them, prepare a report, and send it to my manager." A team of agents plans the work,
researches with tools, reviews its own output, prepares the deliverable, then stops
and waits for a human. Only after approval does anything leave the system.

The point of the project is the part a chatbot does not have: durable pause and
resume around a human decision, with a guarantee that a risky action runs at most
once.

## Goals

- One request flows end to end: submit, plan, research, review loop, draft, pause,
  human decision, resume, act, finish.
- A paused workflow holds no worker. A human may take hours to answer.
- A side effect (sending email) can never happen twice, including across retries,
  worker crashes and repeated approval clicks.
- The browser shows each step live, and a reconnecting browser misses nothing.
- Every task belongs to a user and is invisible to other users.
- Content fetched from the web cannot instruct the agents to take actions.
- Answer quality, token use and cost are measured, not assumed.

## Non-goals

- Multi-tenant organisations, roles beyond "owner of the task", SSO.
- Tools beyond web search, page fetch and email.
- Horizontal autoscaling, Kubernetes manifests.
- A user-editable workflow graph. The graph is fixed in code; the UI only displays it.

## Anti-goals

- An email goes out without an approval record.
- An email goes out twice.
- The reviewer loop runs unbounded and burns tokens.
- A worker sits blocked waiting on a human.

## Constraints

- Existing scaffold: FastAPI in `backend/src/app`, Next.js 16.5 with React 19 and
  Tailwind 4 in `frontend/`. `frontend/AGENTS.md` requires reading the bundled
  Next.js docs before writing frontend code, because this version has breaking changes.
- Python 3.12, managed with uv. Windows development machine, so Celery runs with
  the `solo` pool locally and the default pool in Docker.
- LLM provider is Groq (already in `.env.example`).

## Approaches considered

1. **LangGraph `interrupt` with the Postgres checkpointer, one Celery job per run
   segment (chosen).** The graph saves a checkpoint at the approval node and the
   Celery task returns. The approval API writes the decision and enqueues a new job
   that resumes from the checkpoint. LangGraph owns the control flow; Postgres owns
   the state. This is the only option that frees the worker and survives restarts.
2. **Hand-rolled state machine in Postgres, no LangGraph.** Full control and no
   re-run-from-node-start surprise, but it reimplements checkpointing, loops and
   routing that LangGraph already does, and departs from the stated stack.
3. **Keep the Celery task alive and poll for the decision.** Simple, but it holds a
   worker for hours and loses everything on a worker restart. Rejected: it is the
   failure the project exists to avoid.

Memory store: **pgvector inside PostgreSQL** instead of Chroma. One fewer service,
one backup, and memory writes share a transaction with task records. This was put to
the user as a question; they said "continue" without objecting, so it stands as the
builder's call and is isolated behind a `MemoryStore` interface so Chroma can be
swapped in.

## Design

### Services (Docker Compose)

| Service | Image / process | Purpose |
|---|---|---|
| `postgres` | `pgvector/pgvector:pg17` | Records, checkpoints, events, memory vectors |
| `redis` | `redis:7` | Celery broker, SSE wake-up notifications, rate limits |
| `api` | FastAPI + uvicorn | HTTP API and SSE |
| `worker` | Celery | Runs graph segments |
| `mailpit` | `axllent/mailpit` | Catches email in development |
| `frontend` | Next.js | UI |

### Data model (PostgreSQL, Alembic migrations)

- `users`: id, email (unique), password_hash, created_at.
- `tasks`: id, user_id, prompt, recipient_email, status, result (jsonb), error,
  revision_count, total_input_tokens, total_output_tokens, cost_usd, created_at,
  updated_at. Status is one of `queued`, `running`, `awaiting_approval`,
  `completed`, `rejected`, `failed`, `cancelled`.
- `task_events`: id (bigserial, the replay cursor), task_id, type, agent, payload
  (jsonb), created_at. Append-only.
- `approvals`: id, task_id, kind, payload (jsonb, the draft shown to the human),
  status (`pending`, `approved`, `rejected`, `changes_requested`), feedback,
  decided_by, decided_at, created_at.
- `side_effects`: id, task_id, idempotency_key (unique), kind, status (`pending`,
  `done`, `failed`), result (jsonb), created_at, completed_at.
- `llm_calls`: id, task_id, agent, model, input_tokens, output_tokens, cost_usd,
  latency_ms, created_at.
- `memories`: id, user_id, task_id, content, embedding (vector), created_at.
- LangGraph checkpoint tables, created by the Postgres checkpointer's `setup()`.

### Workflow graph

```
planner → researcher → reviewer ──approve──→ executor → approval_gate → sender → finalize
              ↑           │                     ↑            │
              └──revise───┘ (max 2)             └─changes────┤ (max 3)
                                                             └─reject→ finalize
```

- **planner**: recalls similar past work from memory, produces an ordered step list.
- **researcher**: tool-calling loop over `web_search` and `fetch_page`, bounded by a
  maximum number of tool calls per pass. Produces findings with source URLs.
- **reviewer**: structured verdict (`approve` or `revise` plus feedback). After
  `MAX_REVISIONS` (2) the graph proceeds regardless and records that it did.
- **executor**: writes the report (markdown) and the email draft. Pure: no side effects.
- **approval_gate**: its first statement is `interrupt(...)`. Nothing precedes it,
  so the re-run on resume repeats no work. The pending `approvals` row is written by
  the Celery task after the graph returns interrupted, not inside the node.
- **sender**: the only node with side effects. Idempotency key is
  `"{task_id}:send_email:{approval_id}"`. It inserts into `side_effects` with
  `ON CONFLICT DO NOTHING`; if the row already exists and is `done` it returns the
  stored result without sending. The same key is sent as the SMTP `Message-ID`.
- **finalize**: stores the result, writes a memory of the task, marks the task
  terminal.

### Pause and resume

1. `POST /tasks` inserts the task, emits `task.created`, enqueues `run_task(task_id)`,
   returns 202 immediately.
2. `run_task` invokes the graph with `thread_id = task_id`. When the graph returns
   with an interrupt, the task writes the `approvals` row, sets status
   `awaiting_approval`, emits `approval.requested`, and returns. The worker is free.
3. `POST /approvals/{id}/decision` updates the row with
   `WHERE status = 'pending'` so only the first decision wins (409 otherwise), then
   enqueues `resume_task(task_id, approval_id)`.
4. `resume_task` takes a Postgres advisory lock on the task, then invokes the graph
   with `Command(resume=decision)`. Celery uses `acks_late` so a crashed worker's job
   is redelivered; the advisory lock and the idempotency key make redelivery safe.

### Live updates

Every event is inserted into `task_events` and then announced with a Redis `PUBLISH`
that carries only the task id. The SSE endpoint reads from Postgres: it first replays
all rows with `id > Last-Event-ID`, then waits on the Redis notification (with a
timed fallback poll) and reads new rows. Redis is a wake-up signal only, so a dropped
notification delays an event but never loses it. Each SSE message carries the row id
as its `id:` field, so the browser's automatic reconnect resumes exactly.

### Security

- Email and password login. Passwords hashed with Argon2. JWT access token in an
  `httpOnly`, `SameSite=Lax` cookie. Register, login, logout, me.
- Every task, approval and event query filters by `user_id`. Another user's id
  returns 404, not 403.
- Rate limits on login and task creation (Redis counters).
- Prompt injection: tool output is wrapped in delimiters and labelled as untrusted
  data in the system prompt. The researcher's tools are read-only. The email
  recipient comes only from the task's `recipient_email` field set by the user,
  never from model output. The sender node is reachable only through an approved
  `approvals` row. `fetch_page` blocks private, loopback and link-local addresses
  (SSRF), caps response size and time, and strips scripts and hidden elements.

### Quality and cost

- Every LLM call is recorded in `llm_calls` with tokens, latency and cost from a
  price table in config. Totals roll up to the task.
- Structured JSON logs carry `task_id` and `agent`.
- `backend/evals/`: a fixed dataset of requests with required facts and rubric, a
  runner that executes the graph up to the approval point with real models, and an
  LLM judge that scores each output. Writes a JSON report. Run on demand, not in CI.

### API

`POST /auth/register`, `POST /auth/login`, `POST /auth/logout`, `GET /auth/me`,
`POST /tasks`, `GET /tasks`, `GET /tasks/{id}`, `POST /tasks/{id}/cancel`,
`GET /tasks/{id}/events` (SSE), `GET /approvals?status=pending`,
`POST /approvals/{id}/decision`, `GET /health`.

### Frontend

- `/login`, `/register`.
- `/tasks`: list with status, plus the new-task form (prompt and recipient email).
- `/tasks/[id]`: React Flow graph of the agents with the active node highlighted,
  a live step timeline, the report when ready, and the approval panel when paused.
- `/approvals`: inbox of pending approvals.
- Approval panel: shows the email draft and report; approve, reject, or request
  changes with a comment.

### Testing

- Unit and integration tests with pytest against real Postgres and Redis, with a
  scripted fake LLM so runs are deterministic and free.
- Required cases: pause frees the worker and resume completes; resume delivered
  twice sends one email; double approval returns 409; reviewer loop stops at the
  limit; SSE replay after `Last-Event-ID`; user A cannot read user B's task;
  `fetch_page` refuses private addresses; injected instructions in a web page do not
  change the recipient.

## Left to the builder

File layout, library choices inside the stack above, prompt wording, visual styling,
exact model names (configurable through environment variables).
