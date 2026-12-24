# AgentFlow frontend

Next.js 16 app for AgentFlow. It covers login, the task list, new tasks, a live task view with the agent graph and timeline, and the approval inbox. The root [README](../README.md) describes the whole system.

## Layout

```
app/          routes: /login, /register, /tasks, /tasks/[id], /approvals
components/   task form, timeline, agent graph, approval panel, nav, status badge
lib/          api.ts (typed API client), types.ts (API types), useTaskEvents.ts (live event stream)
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
npm run build
```

Before you change Next.js code, read the guides in `node_modules/next/dist/docs/`. This version has breaking changes; `AGENTS.md` explains more.
