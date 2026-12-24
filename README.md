# Agent Workflow Platform

A user submits a multi-step request, for example *"Research AI agent frameworks,
compare them, prepare a report and email it to my manager."* A team of agents plans
the work, researches it with web tools, reviews its own output, and drafts the report
and the email. Then the workflow **stops and waits for a human**. Only after someone
approves the draft does anything leave the system, and the email is sent **at most
once per approval**, even across retries, worker crashes and repeated clicks (with two
narrow, documented exceptions; see [below](#why-an-email-is-never-sent-twice)).

The parts a chatbot does not have are the point of the project:

- A paused workflow holds no worker. A human may take hours to answer.
- Every step is shown live in the browser, and a reconnecting browser misses nothing.
- Content fetched from the web cannot make the agents act.
- Quality, token use and cost are measured (evals, per-call cost records).

**Stack:** Python 3.12, FastAPI, LangGraph with the Postgres checkpointer, Celery,
Redis, PostgreSQL 17 with pgvector, Groq or Gemini (LLM), Tavily (web search), Gemini
(embeddings for memory). Next.js 16.5, React 19, Tailwind 4, React Flow.

## How a request flows

1. The browser loads pages through the nginx edge, which proxies them to Next.js.
2. The browser sends `POST /api/tasks`. The edge removes `/api`, sets `X-Forwarded-For` and passes it to FastAPI.
3. FastAPI saves the task and a `task.created` event in PostgreSQL, enqueues `run_task(task_id)` in Redis, and answers `202 Accepted` at once.
4. A Celery worker takes the job and runs the graph: planner → researcher ⇄ reviewer → executor. State is checkpointed in PostgreSQL after every step. If the planner cannot do useful work without an answer, the graph first pauses with a question for the user, the same way as in step 5.
5. At `approval_gate` the graph interrupts. The worker writes an approval row, sets the status to `awaiting_approval`, and the job returns. No worker is held while waiting.
6. The browser follows progress on `GET /api/tasks/{id}/events` (SSE, unbuffered, replayed from the events table).
7. The human decides with `POST /api/approvals/{id}/decision`. The first decision wins; later ones get 409.
8. FastAPI enqueues `resume_task(task_id, approval_id)`. A worker resumes from the checkpoint, runs the sender (idempotent) and finalize, and writes `task.completed`.

The workflow graph (fixed in code, displayed by the UI):

```
planner → clarify_gate → researcher → reviewer ──approve──→ executor → approval_gate → sender → finalize
   ↑           │             ↑           │                     ↑            │
   └──answer───┤ (max 1)     └──revise───┘ (max 2)             └─changes────┤ (max 3)
               └─reject→ finalize                                           └─reject→ finalize
```

- **planner** recalls similar past work from memory (pgvector) and writes a step list
  with the assumptions it made.
- **clarify_gate** does nothing unless the planner asked a question, which it does only
  when the request is too unclear to research. The user can answer (the planner plans
  again with the answer), continue with the assumptions, or stop the task. There is at
  most one question per task, and answering it never allows an email to be sent.
- **researcher** calls `web_search` and `fetch_page`, at most 6 tool calls per pass.
- **reviewer** approves or asks for a revision; after 2 revisions the graph moves on
  and records that it did.
- **executor** writes the report and the email draft. It has no side effects.
- **approval_gate** pauses for the human: approve, reject, or request changes
  (at most 3 change requests; the executor redrafts with the feedback). Next to the draft
  it shows the agents' concerns: a review that did not pass or had low confidence, failed
  searches, and questions the research could not settle.
- **sender** is the only node with a side effect: it sends the email.
- **finalize** stores the result and a memory of the task.

Task status values: `queued`, `running`, `awaiting_approval`, `completed`,
`rejected`, `failed`, `cancelled`.

## Running it

Requirements: Docker with Compose v2.24 or newer.

1. Copy `backend/.env.example` to `backend/.env`. **Before the first start, set
   `JWT_SECRET` to 32 or more random characters**; the stack refuses to start without
   it. Generate one with:

   ```sh
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

   Then fill in the API keys. If a value contains `$`, wrap it in single quotes
   (`JWT_SECRET='abc$def'`): Compose would otherwise try to substitute it.

   | Variable | Needed for | Where to get it |
   |---|---|---|
   | `JWT_SECRET` | the stack to start at all | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
   | `GROQ_API_KEY` or `GEMINI_API_KEY` | every agent (LLM calls); one of the two is enough | console.groq.com, aistudio.google.com |
   | `TAVILY_API_KEY` | web search | tavily.com |
   | `GEMINI_API_KEY` | also memory embeddings (without it, memory is skipped and tasks still run) | aistudio.google.com |

   `LLM_PROVIDER` picks who runs the agents: `auto` (the default) uses Groq when
   `GROQ_API_KEY` is set and Gemini otherwise; `groq` or `gemini` forces one. The models
   are `GROQ_MODEL` (default `openai/gpt-oss-120b`) and `GEMINI_MODEL` (default
   `gemini-3.5-flash-lite`). On free tiers, set `LLM_PROVIDER=gemini`: see
   [Choosing the LLM provider](#choosing-the-llm-provider).

   The Compose stack runs with `APP_ENV=production`, which refuses to start the
   backend with a JWT secret shorter than 32 characters or the development default.
   It is set from `AGENTFLOW_APP_ENV` (default `production`), not from `APP_ENV`, so an
   `APP_ENV` exported in your shell for host development cannot downgrade the stack;
   `AGENTFLOW_APP_ENV=development docker compose up -d` does so on purpose.
   Registration, login and the health check work without the API keys; running a
   task needs an LLM key and Tavily. Without an LLM key, creating a task answers 503 and
   says which key to add.

2. Start everything:

   ```sh
   docker compose up --build -d
   ```

3. Open <http://localhost:8080>, register, and submit a task. Sent email lands in
   Mailpit at <http://localhost:8025>; nothing is delivered to a real inbox. The API's
   interactive docs are at <http://localhost:8080/api/docs>.

   Use Chrome or Firefox locally: the stack runs in production mode, so the session
   cookie is `Secure`, and Safari may refuse a `Secure` cookie on `http://localhost`
   (log in then appears to do nothing). Serve the edge over HTTPS to use Safari.

| Service | What it runs | Host address |
|---|---|---|
| `edge` | nginx: the only entry point; `/api/*` to the API, the rest to the frontend | 127.0.0.1:8080 |
| `frontend` | Next.js standalone server | not published |
| `migrate` | `alembic upgrade head` once per `up`, then exits | - |
| `api` | uvicorn (API and SSE); starts after `migrate` succeeds | not published (`/api/health` and the Swagger UI at `/api/docs` through the edge) |
| `worker` | `celery -A app.worker worker --concurrency=4` | - |
| `beat` | `celery -A app.worker beat`: the reconciler every 60 s (exactly one) | - |
| `postgres` | `pgvector/pgvector:pg17` | 127.0.0.1:5433 |
| `redis` | `redis:7`: Celery broker, SSE wake-ups, rate limits | 127.0.0.1:6380 |
| `mailpit` | catches outgoing email | 127.0.0.1:1025 (SMTP), 127.0.0.1:8025 (UI) |

Every port is bound to loopback only. `docker compose down` stops the stack and keeps
the data volumes; `docker compose down -v` deletes the database too. To debug the api
or frontend directly, use `docker compose exec api ...`; they are deliberately not
published, because the API trusts the edge's `X-Forwarded-For` (see
[the edge](#the-edge-and-client-addresses)).

Migrations run in the one-shot `migrate` service. The api, worker and beat wait for it
to exit successfully, so no process sees an old schema, and scaling the api never
starts several migrations at once.

The frontend's `API_URL` is fixed when the image is built (the `/api` rewrite is
compiled in), so it is a build argument in `docker-compose.yml`. Behind the edge,
`/api` never reaches Next.js; the rewrite serves `npm run dev` and direct use.

**Email provider.** Without SMTP settings, mail goes to Mailpit (the container
defaults are in `backend/docker/compose.env`; `backend/.env` is read after it and wins). For
a real provider, set in `backend/.env`:

```sh
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_FROM=reports@example.com
SMTP_STARTTLS=true          # upgrade with STARTTLS; certificate and host name are verified
SMTP_USERNAME=apikey        # log in when set
SMTP_PASSWORD=...
```

To deploy for real, terminate TLS at (or in front of) the edge; the session cookie is
`Secure` in production.

### Using Neon (or any managed Postgres)

The `postgres` service is the local database for development and tests (its init
script also creates `agentflow_test`). The backend services use it only when
`backend/.env` sets no `DATABASE_URL`; the default lives in `backend/docker/compose.env`,
which `backend/.env` overrides. To use Neon:

1. In the Neon console, copy the **direct** connection string: turn *Connection
   pooling* off, so the host has no `-pooler` in it. The pooled endpoint runs
   PgBouncer in transaction mode, which breaks the session advisory lock that keeps
   two jobs off one task and LangGraph's checkpointer, so the app refuses a `-pooler`
   host at startup with an explanation.
2. Put it in `backend/.env` as `DATABASE_URL`. Keep `?sslmode=require` (and
   `channel_binding=require` if Neon includes it); the `postgresql://` and
   `postgres://` forms are both accepted. If the password contains `$`, quote the value
   in single quotes.
3. `docker compose up --build -d`. The `migrate` service applies the migrations on the
   first start; migration 0001 runs `CREATE EXTENSION IF NOT EXISTS vector` (pgvector
   0.8 or newer). The local `postgres` container still starts, for tests and
   `backend-dev`; tests always use the local `agentflow_test` database.

Connections: Neon suspends an idle compute after about 5 minutes, so pooled
connections are checked before use (`pool_pre_ping`) and replaced after 4 minutes.
Each process (the api, each of the worker's 4 processes, beat) keeps up to 10
pooled connections, plus one per running segment for its task lock and checkpointer,
so the stack can open up to about 70 at peak. Keep that under your plan's connection
limit (or lower `--concurrency`).

## Choosing the LLM provider

**On free tiers, set `LLM_PROVIDER=gemini` in `backend/.env`.** `auto` prefers Groq when
both keys are set, and Groq's free tier (about 8,000 tokens per minute) is too small for
research tasks: the researcher's requests grow with every page it reads. The worker logs
a warning at startup when `auto` finds both keys.

To run on Groq's free tier anyway, make the requests smaller:

```sh
LLM_CONTEXT_CHAR_BUDGET=12000
TOOL_RESULT_MAX_CHARS=2000
```

- `TOOL_RESULT_MAX_CHARS` (default 8000) is what is kept of each page or search.
- `LLM_CONTEXT_CHAR_BUDGET` (default 60000) limits all tool results in one request.
  Beyond it, the oldest results are cut to their first 600 characters.

The limit is per minute, so tasks on that tier still pause for rate limits, and the
agents see less of each source. A request the provider refuses as too large is not
retried; the task fails and says so.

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
   the paused state lives only in Postgres. A question from the planner pauses at
   `clarify_gate` in the same way, with an approval row of kind `clarification`.
3. `POST /approvals/{id}/decision` updates the approval in one statement that locks
   the task row and changes the approval only while it is `pending` and the task is
   still `awaiting_approval`. The first decision wins; later ones get 409. A decision
   on a cancelled task gets 409 and enqueues nothing. Then it enqueues
   `resume_task(task_id, approval_id)`.
4. `resume_task` resumes the graph from the checkpoint with the decision. Approve runs
   the sender; request changes loops back to the executor and pauses again; reject
   finishes as `rejected`.

Provider hiccups: a rate limit (429) or server error (5xx) from Groq or Gemini is
retried like a dropped connection, waiting for the delay the provider asks for (up to
60 s) or the usual backoff; after 3 retries the task fails with "The AI provider is
busy". A rejected or missing API key is not retried: the task fails at once and says so.
A retried research pass reuses the results of identical tool calls the task made in the
last hour (kept in Redis), so it does not pay for the same search twice.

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
   lands first (nothing is sent) or waits for the send to finish, and then gets 409
   ("The email has already been sent"): a sent email is never hidden behind a
   cancelled task.
4. It sends, then records `done` with the result. A failed send is recorded `failed`
   and the job retries it, up to 3 times with backoff, then fails the task. Each retry
   finds the row `failed`, not `done`, and sends again. A permanent refusal (an SMTP
   5xx reply, such as an unknown recipient or bad credentials) is not retried: the task
   fails with a readable message.
5. The sender only runs for a `send_email` approval that is `approved` for that task
   (an answered question is a different kind and is refused), and the
   recipient is read only from `tasks.recipient_email`, which the user typed. No code
   path takes it from model output.

So the guarantee is **at most once per approval**, with two narrow exceptions,
documented in `sender.py`, in which a retry can deliver a second copy:

- the process dies after the SMTP server accepted the message but before `done`
  commits;
- the connection times out while waiting for the server's reply to the end of the
  message, so the server may have accepted a message the mailer reports as failed.

Every attempt uses the same SMTP `Message-ID` (`<task_id.send_email.approval_id@agentflow>`),
so a receiver can drop such a copy.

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
finishing fails its task instead of crashing workers forever. A task found stuck again
after 3 re-enqueues within a day is failed ("kept stalling") rather than retried
forever, and each sweep takes the longest-stuck tasks first.

Run exactly one beat. A second one (`docker compose up --scale beat=2`) schedules
every sweep twice; the Redis claim makes the duplicate harmless, but it is wasted
work. Beat's healthcheck checks that its schedule file was rewritten in the last six
minutes, which it does while it ticks.

A job is acknowledged only when it finishes. Redis redelivers an unacknowledged job
after the visibility timeout, 20 minutes (above the 15-minute job time limit, so a
running job is never delivered twice). `docker compose stop worker` sends SIGQUIT,
Celery's cold shutdown: running jobs get 50 seconds (`worker_soft_shutdown_timeout`)
to finish, then the unfinished ones are cancelled and their messages go straight back
to the queue, where the next worker picks them up and continues from the checkpoint.
The container's 60-second stop grace period leaves room for that. (Celery's warm
shutdown on SIGTERM would wait for jobs with no limit, until Docker's SIGKILL left
them for the visibility timeout.)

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
  only talks to one origin (the edge). Logout revokes the token's id in Redis.
- **Passwords:** "Forgot password" always answers 202, with the same work for known and
  unknown addresses, and a Celery job emails the link. Its token is 32 random bytes,
  works once and expires in 30 minutes; the database stores only its SHA-256, and it
  never enters the queue or a log. A newer link replaces an older one. A reset or a
  change ends every session issued before it (the JWT's `iat` against
  `users.password_changed_at`); a change keeps the current device logged in. Links
  start with `PUBLIC_APP_URL` (default `http://localhost:8080`).
- **Ownership:** every task, approval and event query filters by the caller. Another
  user's resource answers **404, never 403**, so ids cannot be probed.
- **Rate limits** (Redis fixed windows): registration 5 per hour per IP; login 20 per
  minute per IP and 5 per minute per email; forgotten passwords 3 per hour per email and
  10 per hour per IP; password changes 5 per 15 minutes per user; task creation 10 per
  minute per user.
  `POST /tasks` also honours an `Idempotency-Key` header for 24 hours. A user may hold
  at most 5 live event streams at once; a sixth gets 429.
- **Request size:** bodies over 64 KiB get 413, at the edge for `/api` and in the app,
  whether declared by `Content-Length` or streamed chunked. Prompts are 1 to 4000
  characters.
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

### The edge and client addresses

Rate limits are per client IP, and `X-Forwarded-For` is a header any client can send.
`TRUSTED_PROXY_COUNT` tells the API how many proxies in front of it set that header;
at 0 the header is ignored.

In the Compose stack the nginx `edge` (`backend/docker/edge/nginx.conf`) is the only published
entry point. It **overwrites** `X-Forwarded-For` with the address that connected to
it (`$remote_addr`), rather than appending to what the client sent, so a spoofed value
is discarded. The api runs with `TRUSTED_PROXY_COUNT=1` and therefore counts the real
client. Two requests with different forged `X-Forwarded-For` values land in the same
rate-limit bucket. The api and frontend publish no ports, because a caller that
reached the API without the edge could choose its own address.

The Next.js `/api` rewrite does not add or append `X-Forwarded-For`; it passes on what
the client sent. That is why `/api` goes from the edge straight to the API, and why
the rewrite is only for development.

On Docker Desktop every host client reaches the edge from the Docker gateway address,
so local requests share one bucket. On a Linux host or behind a cloud load balancer,
the edge sees real addresses. If another proxy sits in front of the edge, make the edge
trust it (nginx `set_real_ip_from` and `real_ip_header`), so `$remote_addr` is that
proxy's client.

The edge streams `/api/tasks/{id}/events` unbuffered (no proxy buffering, no cache, no
gzip, a one-hour read timeout), so an event reaches the browser about 0.1 s after it is
written. It also honours the API's `X-Accel-Buffering: no`, and it limits `/api`
request bodies to 64 KiB, matching the app.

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
check that exactly one email went to the task's recipient, check that a repeated
decision gets 409 without a second email, and replay the event stream from 0.

Evals (`backend/evals/`) run a fixed dataset of requests through the real agents up
to the approval gate (no email is ever sent), score each report with an LLM judge,
and record tokens and cost. They call the LLM provider and Tavily, so they cost money, and run on
demand, not in CI. They need the API keys in `backend/.env`:

```sh
docker compose run --rm backend-dev uv run python -m evals.run --out evals/results/run.json
```

Exit status 0 means every row passed and the mean relevance is at least 3.5.

## Repository layout

```
.gitignore
docker-compose.yml     the whole stack (plus the backend-dev profile)
README.md
backend/
  Dockerfile           production image for migrate, api, worker and beat
  Dockerfile.dev       Linux shell for development commands
  alembic/             migrations
  src/app/             FastAPI app, Celery worker, LangGraph workflow, tools
  evals/               dataset, runner and judge
  tests/               pytest suite
  docker/
    compose.env        container defaults for the backend services (local DB, Mailpit)
    edge/nginx.conf    the edge (the stack's entry point)
    postgres/          creates the test database when the local postgres first starts
  docs/
    design/            design spec (architecture and decisions)
    plans/             implementation plan
frontend/
  Dockerfile           multi-stage Next.js standalone build
  app/                 pages: /login, /register, /tasks, /tasks/[id], /approvals
  components/          task form, timeline, agent graph, approval panel
```
