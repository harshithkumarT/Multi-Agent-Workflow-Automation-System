# Agent Workflow Platform

A user submits a multi-step request, for example *"Research AI agent frameworks,
compare them, prepare a report and email it to my manager."* A team of agents plans
the work, researches it with web tools, reviews its own output, and drafts the report
and the email. Then the workflow **stops and waits for a human**. Only after someone
approves the draft does anything leave the system, and the email is sent **exactly
once**, even across retries, worker crashes and repeated clicks.

The parts a chatbot does not have are the point of the project:

- A paused workflow holds no worker. A human may take hours to answer.
- Every step is shown live in the browser, and a reconnecting browser misses nothing.
- Content fetched from the web cannot make the agents act.
- Quality, token use and cost are measured (evals, per-call cost records).

**Stack:** Python 3.12, FastAPI, LangGraph with the Postgres checkpointer, Celery,
Redis, PostgreSQL 17 with pgvector, Groq (LLM), Tavily (web search), Gemini
(embeddings for memory). Next.js 16.5, React 19, Tailwind 4, React Flow.

## How a request flows

```mermaid
sequenceDiagram
    participant B as Browser
    participant F as Next.js (frontend)
    participant A as FastAPI (api)
    participant P as PostgreSQL
    participant R as Redis
    participant W as Celery worker

    B->>F: POST /api/tasks
    F->>A: POST /tasks (same-origin rewrite)
    A->>P: insert task, event task.created
    A->>R: enqueue run_task(task_id)
    A-->>B: 202 Accepted
    W->>R: take run_task
    W->>P: planner → researcher ⇄ reviewer → executor (checkpoint after every step)
    W->>P: graph interrupts at approval_gate: approval row, status awaiting_approval
    Note over W: the job returns; no worker is held while waiting
    B->>F: GET /api/tasks/{id}/events (SSE, replayed from the events table)
    B->>F: POST /api/approvals/{id}/decision
    F->>A: decision (first one wins, 409 for the rest)
    A->>R: enqueue resume_task(task_id, approval_id)
    W->>P: resume from the checkpoint → sender (idempotent) → finalize
    W->>P: event task.completed
```

The workflow graph (fixed in code, displayed by the UI):

```
planner → researcher → reviewer ──approve──→ executor → approval_gate → sender → finalize
              ↑           │                     ↑            │
              └──revise───┘ (max 2)             └─changes────┤ (max 3)
                                                             └─reject→ finalize
```

- **planner** recalls similar past work from memory (pgvector) and writes a step list.
- **researcher** calls `web_search` and `fetch_page`, at most 6 tool calls per pass.
- **reviewer** approves or asks for a revision; after 2 revisions the graph moves on
  and records that it did.
- **executor** writes the report and the email draft. It has no side effects.
- **approval_gate** pauses for the human: approve, reject, or request changes
  (at most 3 change requests; the executor redrafts with the feedback).
- **sender** is the only node with a side effect: it sends the email.
- **finalize** stores the result and a memory of the task.

Task status values: `queued`, `running`, `awaiting_approval`, `completed`,
`rejected`, `failed`, `cancelled`.

## Running it

Requirements: Docker with Compose v2.24 or newer.

1. Copy `backend/.env.example` to `backend/.env` and fill in:

   | Variable | Needed for | Where to get it |
   |---|---|---|
   | `JWT_SECRET` | the stack to start at all | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
   | `GROQ_API_KEY` | every agent (LLM calls) | console.groq.com |
   | `TAVILY_API_KEY` | web search | tavily.com |
   | `GEMINI_API_KEY` | memory embeddings (optional: without it, memory is skipped and tasks still run) | aistudio.google.com |

   The Compose stack runs with `APP_ENV=production`, which refuses to start the
   backend with a JWT secret shorter than 32 characters or the development default.
   Registration, login and the health check work without the API keys; running a
   task needs at least Groq and Tavily.

2. Start everything:

   ```sh
   docker compose up --build -d
   ```

3. Open <http://localhost:3000>, register, and submit a task. Sent email lands in
   Mailpit at <http://localhost:8025>; nothing is delivered to a real inbox.

| Service | What it runs | Host address |
|---|---|---|
| `frontend` | Next.js standalone server; proxies `/api/*` to the API | 127.0.0.1:3000 |
| `api` | `alembic upgrade head`, then uvicorn (API and SSE) | 127.0.0.1:8000 (`/docs`, `/health`) |
| `worker` | `celery -A app.worker worker --concurrency=4` | - |
| `beat` | `celery -A app.worker beat`: the reconciler every 60 s (exactly one) | - |
| `postgres` | `pgvector/pgvector:pg17` | 127.0.0.1:5433 |
| `redis` | `redis:7`: Celery broker, SSE wake-ups, rate limits | 127.0.0.1:6380 |
| `mailpit` | catches outgoing email | 127.0.0.1:1025 (SMTP), 127.0.0.1:8025 (UI) |

Every port is bound to loopback only. `docker compose down` stops the stack and keeps
the data volumes; `docker compose down -v` deletes the database too.

The frontend's `API_URL` is fixed when the image is built (the `/api` rewrite is
compiled in), so it is a build argument in `docker-compose.yml`, not a runtime
setting. To deploy for real, put a TLS-terminating proxy in front of the frontend
(the session cookie is `Secure` in production) and replace Mailpit with a real SMTP
server (`SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`).

## Local development

All backend commands run from `backend/` with uv. On the original development
machine, Windows Smart App Control blocks psycopg's bundled libpq DLL, so backend
code runs in the `backend-dev` Linux container instead; see
[backend/README.md](backend/README.md).

```sh
# Infrastructure only
docker compose up -d postgres redis mailpit

# Backend (from backend/): migrate, then serve on http://localhost:8000
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --app-dir src --reload

# Worker (from backend/). The project is not an installed package, so --workdir src.
uv run celery --workdir src -A app.worker worker --loglevel=INFO
# Windows: Celery's default prefork pool does not work there; use the solo pool.
uv run celery --workdir src -A app.worker worker --loglevel=INFO --pool=solo

# Beat, for the reconciler (one per deployment)
uv run celery --workdir src -A app.worker beat --loglevel=INFO

# Frontend (from frontend/), on http://localhost:3000; proxies /api to API_URL
cp .env.local.example .env.local
npm install
npm run dev
```

`frontend/AGENTS.md` applies to anyone changing the frontend: this Next.js version
has breaking changes, so read the bundled docs in `node_modules/next/dist/docs/`
before writing Next.js code.

## How pause and resume work

The graph runs on LangGraph with a PostgreSQL checkpointer, `thread_id = task_id`.
Each Celery job runs one **segment**: from wherever the checkpoint stands to the next
pause or the end.

1. `POST /tasks` inserts the task, emits `task.created`, enqueues `run_task` and
   answers 202 straight away.
2. `run_task` runs the graph until the `approval_gate` node calls `interrupt()`. The
   job then writes a `pending` approval row holding the draft, sets the task to
   `awaiting_approval`, emits `approval.requested` **and returns**. The worker is free;
   the paused state lives only in Postgres.
3. `POST /approvals/{id}/decision` updates the approval in one statement that locks
   the task row and changes the approval only while it is `pending` and the task is
   still `awaiting_approval`. The first decision wins; later ones get 409. A decision
   on a cancelled task gets 409 and enqueues nothing. Then it enqueues
   `resume_task(task_id, approval_id)`.
4. `resume_task` resumes the graph from the checkpoint with the decision. Approve runs
   the sender; request changes loops back to the executor and pauses again; reject
   finishes as `rejected`.

Safety under redelivery: jobs are acknowledged late (`task_acks_late`, prefetch 1), so
a crashed worker's job is delivered again. A session-level Postgres advisory lock per
task means two jobs never run one task's graph at once, and the graph is checkpointed
after every step, so a redelivered job continues from the last finished step. A
decision that is not the newest one for the task is ignored.

## Why an email is never sent twice

The sender node goes through `run_side_effect` (`backend/src/app/workflow/sender.py`):

1. The idempotency key is exactly `"{task_id}:send_email:{approval_id}"`. The sender
   inserts a `side_effects` row with that unique key (`ON CONFLICT DO NOTHING`), then
   locks the row (`SELECT ... FOR UPDATE`).
2. If the row is already `done`, it returns the stored result without sending. A
   concurrent job with the same key waits on the row lock, then finds it `done`.
3. It locks the task row too and checks for **cancellation**: a cancelled task never
   sends. The task row stays locked until the outcome is recorded, so a cancel either
   lands first (nothing is sent) or waits for the send to finish.
4. It sends, then records `done` with the result. A failed send is recorded `failed`
   and the job's retry sends again, once.
5. The sender only runs for an approval that is `approved` for that task, and the
   recipient is read only from `tasks.recipient_email`, which the user typed. No code
   path takes it from model output.

Every attempt uses the same SMTP `Message-ID` (`<task_id.send_email.approval_id@agentflow>`).
Two narrow windows remain, documented in `sender.py`: the process dying after the SMTP
server accepted the message but before `done` commits, and a timeout while waiting
for the server's reply to the message body. A receiver can drop such a copy by its
Message-ID.

## The reconciler

Celery beat runs `reconcile_stuck_tasks` every 60 seconds (`backend/src/app/worker.py`).
It re-enqueues the job of any task whose job looks lost:

- `queued` for more than 2 minutes (a crash between committing the task and
  enqueueing it, or a lost message);
- `awaiting_approval` with a decided newest approval for more than 1 minute (the
  resume was never enqueued);
- `running` for longer than the job time limit plus 2 minutes (the job vanished).

It needs no lock of its own: the jobs are idempotent (task lock, stale-decision
check, interrupt ids, the side-effect key), a short Redis claim stops overlapping
sweeps from enqueuing a task twice, and a message delivered more than 5 times without
finishing fails its task instead of crashing workers forever. Run exactly one beat.

## Live progress

Every step is appended to `task_events`; its `bigserial` id is the cursor. Redis
`PUBLISH` carries only the task id, as a wake-up. `GET /tasks/{id}/events` streams
Server-Sent Events: it replays every row after `Last-Event-ID` (or `?after=`), then
waits for a wake-up or a 2-second poll. A dropped notification delays an event but
never loses it. After the task's final event the stream ends, and a reconnect gets
204 so the browser stops retrying.

## Security

- **Sessions:** email and password, Argon2 hashes. The JWT goes in an `httpOnly`,
  `SameSite=Lax` cookie (`Secure` in production), first-party because the browser
  only talks to the frontend's origin. Logout revokes the token's id in Redis.
- **Ownership:** every task, approval and event query filters by the caller. Another
  user's resource answers **404, never 403**, so ids cannot be probed.
- **Rate limits** (Redis fixed windows): registration 5 per hour per IP; login 20 per
  minute per IP and 5 per minute per email; task creation 10 per minute per user.
  `POST /tasks` also honours an `Idempotency-Key` header for 24 hours.
- **Request size:** bodies over 64 KiB get 413, whether declared by `Content-Length`
  or streamed chunked. Prompts are 1 to 4000 characters.
- **SSRF guard:** `fetch_page` resolves every hop (the URL and up to 3 redirects),
  requires every address to be public (no private, loopback, link-local or reserved
  ranges), connects to the checked address so DNS cannot change between check and
  connect, and caps time (10 s) and decoded size (2 MB).
- **Prompt injection:** tool output reaches the model only inside an
  `<untrusted_content>` envelope it cannot close early, labelled as data in the system
  prompts. HTML is reduced to visible text (scripts, styles and hidden elements are
  removed). The researcher's tools are read-only, the sender is reachable only through
  an approved approval, and the recipient never comes from model output.
- **Production settings:** `APP_ENV=production` refuses a weak `JWT_SECRET`. Images
  run as non-root users and contain no `.env` file.

### Rate limits behind proxies

Rate limits are per client IP. `TRUSTED_PROXY_COUNT` says how many proxies in front of
the API append to `X-Forwarded-For`; at 0 the header is ignored, because anyone can
send it. The Next.js `/api` rewrite neither adds nor appends that header: it forwards
whatever the client sent, unchanged. So in the Compose stack the count stays 0 and the
API counts every browser under the frontend container's address, which means the
per-IP limits are shared by all users. In a real deployment, put a proxy that appends
`X-Forwarded-For` (nginx, a cloud load balancer) in front of the frontend, make it the
only way in, and set `TRUSTED_PROXY_COUNT=1` for the `api` service. Next.js passes the
proxy's header through untouched, so it does not count as a hop.

## Tests and evals

Tests run against real PostgreSQL (database `agentflow_test`) and Redis (db 1) from
Compose, with a scripted `FakeLLM`; no test calls a paid API.

```sh
# From the repository root
docker compose run --rm backend-dev uv run pytest -q
docker compose run --rm backend-dev uv run ruff check .

# Frontend (from frontend/)
npm run lint
npm run build
```

`backend/tests/test_e2e.py` drives the whole HTTP path with Celery in eager mode:
register, create a task, wait for `awaiting_approval`, approve, wait for `completed`,
check that exactly one email went to the task's recipient, and replay the event
stream from 0.

Evals (`backend/evals/`) run a fixed dataset of requests through the real agents up
to the approval gate (no email is ever sent), score each report with an LLM judge,
and record tokens and cost. They call Groq and Tavily, so they cost money, and run on
demand, not in CI. They need the API keys in `backend/.env`:

```sh
docker compose run --rm backend-dev uv run python -m evals.run --out evals/results/run.json
```

Exit status 0 means every row passed and the mean relevance is at least 3.5.

## Repository layout

```
docker-compose.yml     the whole stack (plus the backend-dev profile)
backend/
  Dockerfile           production image for api, worker and beat
  Dockerfile.dev       Linux shell for development commands
  alembic/             migrations
  src/app/             FastAPI app, Celery worker, LangGraph workflow, tools
  evals/               dataset, runner and judge
  tests/               pytest suite
frontend/
  Dockerfile           multi-stage Next.js standalone build
  app/                 pages: /login, /register, /tasks, /tasks/[id], /approvals
  components/          task form, timeline, agent graph, approval panel
docker/postgres/       creates the test database on first start
docs/design/           design spec (architecture and decisions)
docs/plans/            implementation plan
```
