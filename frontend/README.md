# AgentFlow frontend

Next.js 16 app for AgentFlow. It covers login, the task list, new tasks, a live task view with the agent graph and the run trace, and the approval inbox. When the agents hand off to you, the task page shows either their question to answer or the email to approve; the inbox lists both. The root [README](../README.md) describes the whole system.

## Layout

```
app/          routes: /login, /register, /tasks, /tasks/[id], /approvals
components/   task form, run trace (TaskTimeline), agent graph, approval and clarification panels, nav, status badge
lib/          api.ts (typed API client), types.ts (API types), useTaskEvents.ts (live event stream),
              trace.ts (event log to trace steps)
proxy.ts      redirects visitors without a session cookie to /login
```

## How it talks to the API

The browser only calls same-origin `/api/*`. `next.config.ts` rewrites these calls to `API_URL` (default `http://localhost:8000`), which keeps the httpOnly `access_token` cookie first-party. `API_URL` is read at **build time**, so pass it as a build argument when you build the Docker image.

## Development

```bash
cp .env.local.example .env.local   # set API_URL if the API is not on :8000
npm install
npm run dev                        # http://localhost:3000
npm run lint
npm test                           # the trace logic, on Node's own test runner
npm run build
```

Before you change Next.js code, read the guides in `node_modules/next/dist/docs/`. This version has breaking changes; `AGENTS.md` explains more.
