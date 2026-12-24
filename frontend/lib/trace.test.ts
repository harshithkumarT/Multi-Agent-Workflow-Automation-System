import assert from "node:assert/strict";
import { test } from "node:test";
import { concernsOf, webUrl } from "./payload.ts";
import { buildTrace, readableArgument, type AgentStep, type Handoff, type ToolCall } from "./trace.ts";
import type { TaskEvent } from "./types.ts";

type Entry = [type: string, agent: string | null, payload?: Record<string, unknown>];

/** Events one second apart, numbered from 1. */
const log = (...entries: Entry[]): TaskEvent[] =>
  entries.map(([type, agent, payload = {}], index) => ({
    id: index + 1,
    type,
    agent,
    payload,
    created_at: new Date(Date.UTC(2026, 0, 1, 0, 0, index)).toISOString(),
  }));

const steps = (events: TaskEvent[]) =>
  buildTrace(events).filter((row): row is AgentStep => row.kind === "step");
const handoffs = (events: TaskEvent[]) =>
  buildTrace(events).filter((row): row is Handoff => row.kind === "handoff");
const calls = (step: AgentStep): ToolCall[] =>
  step.items.flatMap((item) => (item.type === "tool" ? [item.call] : []));

const search = (query: string, call_id?: string): Entry => [
  "tool.called",
  "researcher",
  { name: "web_search", arguments: JSON.stringify({ query }), ...(call_id && { call_id }) },
];

test("a step carries its plan, memories, duration, tokens and cost", () => {
  const [planner, ...rest] = steps(
    log(
      ["task.created", null],
      ["agent.started", "planner"],
      ["memory.recalled", "planner", { count: 2, items: ["one", "two"] }],
      [
        "agent.completed",
        "planner",
        {
          steps: 2,
          plan: ["a", "b"],
          assumptions: ["c"],
          clarifying_question: null,
          duration_ms: 4200,
          input_tokens: 10,
          output_tokens: 5,
          cost_usd: "0.0012",
          model: "m",
        },
      ],
    ),
  );
  assert.equal(rest.length, 0);
  assert.equal(planner.state, "done");
  assert.equal(planner.problem, false);
  assert.equal(planner.outcome, "Made a plan of 2 steps");
  assert.deepEqual(
    [planner.durationMs, planner.inputTokens, planner.outputTokens, planner.costUsd, planner.model],
    [4200, 10, 5, "0.0012", "m"],
  );
  assert.deepEqual(planner.items, [
    { id: 3, type: "recalled", count: 2, items: ["one", "two"] },
    { id: 4, type: "plan", steps: ["a", "b"], assumptions: ["c"], question: null },
  ]);
});

test("results are paired by call_id, whatever order they arrive in", () => {
  const [step] = steps(
    log(
      ["agent.started", "researcher", { pass: 1 }],
      search("first", "a"),
      search("second", "b"),
      ["tool.result", "researcher", { name: "web_search", call_id: "b", ok: false, duration_ms: 9 }],
      [
        "tool.result",
        "researcher",
        { name: "web_search", call_id: "a", ok: true, cached: true, sources: ["https://x.test"] },
      ],
    ),
  );
  const [first, second] = calls(step);
  assert.deepEqual([first.target, first.state, first.reused], ["first", "ok", true]);
  assert.deepEqual(first.sources, ["https://x.test"]);
  assert.deepEqual([second.target, second.state, second.durationMs], ["second", "failed", 9]);
  assert.equal(step.state, "running");
  assert.equal(step.problem, true);
});

test("events from before call_id are paired in order, and failures are read from the text", () => {
  const [step] = steps(
    log(
      ["agent.started", "researcher", { pass: 1 }],
      search("first"),
      ["tool.result", "researcher", { name: "web_search", result: "found it" }],
      search("second"),
      ["tool.result", "researcher", { name: "web_search", result: "TOOL_ERROR: timed out" }],
      ["agent.completed", "researcher", { tool_calls: 2, failed: 1, sources: 3 }],
    ),
  );
  assert.deepEqual(
    calls(step).map((call) => [call.target, call.state, call.rawResult]),
    [
      ["first", "ok", "found it"],
      ["second", "failed", "TOOL_ERROR: timed out"],
    ],
  );
  assert.equal(step.outcome, "2 tool calls, 1 failed, 3 sources");
  assert.equal(step.durationMs, 5000);
  assert.equal(step.costUsd, null);
});

test("a result never lands on a call with a different call_id", () => {
  const [step] = steps(
    log(
      ["agent.started", "researcher"],
      search("first", "a"),
      ["tool.result", "researcher", { name: "web_search", call_id: "z", ok: true }],
    ),
  );
  assert.deepEqual(
    calls(step).map((call) => [call.callId, call.state]),
    [
      ["a", "running"],
      ["z", "ok"],
    ],
  );
});

test("a running step says what it is doing now", () => {
  const [step] = steps(log(["agent.started", "researcher"], search("ferry times", "a")));
  assert.equal(step.outcome, "Searching for ferry times");
});

test("arguments cut short are still readable", () => {
  assert.equal(readableArgument('{"query": "caf\\u00e9 prices", "max_results": 5}'), "café prices");
  assert.equal(readableArgument('{"max_results": 5, "query": "a \\"b\\" c'), 'a "b" c…');
  assert.equal(readableArgument('{"url": "https://x.test/caf\\u00'), "https://x.test/caf…");
  assert.equal(readableArgument('{"url": "https://x.test/", "note": "cut'), "https://x.test/");
  assert.equal(readableArgument('{"other": "value"}'), "value");
  assert.equal(readableArgument("not json"), null);
  assert.equal(readableArgument(null), null);
});

test("an answered question is one hand-off, and the plan after it is its own step", () => {
  const events = log(
    ["agent.started", "planner"],
    ["agent.completed", "planner", { steps: 1, plan: ["a"], clarifying_question: "Which city?" }],
    [
      "approval.requested",
      "clarify_gate",
      { approval_id: "1", kind: "clarification", question: "Which city?" },
    ],
    ["approval.decided", null, { approval_id: "1", decision: "approved", kind: "clarification", answer: "Oslo" }],
    ["agent.started", "planner"],
    ["agent.completed", "planner", { steps: 1, plan: ["b"] }],
    ["agent.started", "researcher", { pass: 1 }],
  );
  assert.deepEqual(
    buildTrace(events).map((row) => row.kind),
    ["step", "handoff", "step", "step"],
  );
  const [handoff] = handoffs(events);
  assert.equal(handoff.about, "clarification");
  assert.equal(handoff.question, "Which city?");
  assert.equal(handoff.decision?.answer, "Oslo");
  assert.deepEqual(
    steps(events).map((step) => step.qualifier),
    [null, "after your answer", null],
  );
});

test("a second research pass and a revised draft are labelled", () => {
  const all = steps(
    log(
      ["agent.started", "researcher", { pass: 1 }],
      ["agent.completed", "researcher"],
      ["agent.started", "reviewer"],
      ["review.verdict", "reviewer", { verdict: "revise", feedback: "more", confidence: "low" }],
      ["agent.completed", "reviewer", { verdict: "revise" }],
      ["agent.started", "researcher", { pass: 2 }],
      ["agent.completed", "researcher"],
      ["agent.started", "executor"],
      ["agent.completed", "executor", { email_subject: "Hi", open_questions: 2 }],
      ["approval.requested", "approval_gate", { approval_id: "1", kind: "send_email", concerns: 3 }],
      ["approval.decided", null, { approval_id: "1", decision: "changes_requested" }],
      ["agent.started", "executor"],
    ),
  );
  assert.deepEqual(
    all.map((step) => [step.agent, step.qualifier]),
    [
      ["researcher", null],
      ["reviewer", null],
      ["researcher", "pass 2, after review"],
      ["executor", null],
      ["executor", "after your change request"],
    ],
  );
  assert.equal(all[1].outcome, "Asked for another research pass");
  assert.equal(all[3].outcome, "Drafted the report and email, 2 open questions");
});

test("a reopened approval waits again, and the retried decision answers it", () => {
  const events = log(
    ["approval.requested", "approval_gate", { approval_id: "1", kind: "send_email", concerns: 3 }],
    ["approval.decided", null, { approval_id: "1", decision: "approved" }],
    ["approval.reopened", null, { approval_id: "1" }],
  );
  const [waiting] = handoffs(events);
  assert.deepEqual([waiting.decision, waiting.reopened, waiting.concerns], [null, true, 3]);

  const retried = { ...events[1], id: 4 };
  const [decided, ...others] = handoffs([...events, retried]);
  assert.equal(others.length, 0);
  assert.deepEqual([decided.decision?.decision, decided.reopened], ["approved", false]);
});

test("a redelivered job closes the cut-off run and marks the new one", () => {
  const [first, second, third] = steps(
    log(
      ["agent.started", "researcher", { pass: 2 }],
      search("x", "a"),
      ["agent.started", "researcher", { pass: 2 }],
      ["agent.started", "researcher", { pass: 2 }],
    ),
  );
  assert.equal(first.state, "interrupted");
  assert.equal(calls(first)[0].state, "unfinished");
  assert.equal(second.qualifier, "pass 2, after review, restarted");
  assert.equal(third.qualifier, "pass 2, after review, restarted");
});

test("the end of the task settles the open step and unanswered hand-offs", () => {
  const failed = log(
    ["agent.started", "researcher"],
    ["task.failed", null, { error: "The research step failed." }],
  );
  const [step] = steps(failed);
  assert.deepEqual([step.state, step.problem], ["failed", true]);
  const last = buildTrace(failed).at(-1);
  assert.ok(last?.kind === "event" && last.bad && last.detail === "The research step failed.");

  const [handoff] = handoffs(
    log(["approval.requested", "approval_gate", { approval_id: "1" }], ["task.cancelled", null]),
  );
  assert.deepEqual([handoff.about, handoff.closed], ["send_email", true]);
});

test("concerns and links accept only well-formed values", () => {
  assert.deepEqual(concernsOf({}), []);
  assert.deepEqual(concernsOf({ concerns: [null, { source: "reviewer", text: "Thin" }, { text: 3 }] }), [
    { source: "reviewer", text: "Thin" },
  ]);
  assert.equal(webUrl("javascript:alert(1)"), null);
  assert.equal(webUrl("https://x.test/a")?.host, "x.test");
});
