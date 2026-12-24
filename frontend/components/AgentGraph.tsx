"use client";

import {
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import "@xyflow/react/style.css";
import { useMemo } from "react";
import { AGENT_LABELS } from "@/lib/format";
import type { TaskEvent } from "@/lib/types";

// The graph as built in backend/src/app/workflow/graph.py:
//   planner -> clarify_gate -> researcher -> reviewer -> executor -> approval_gate -> sender -> finalize
// and back or ahead:
//   clarify_gate -(answer)-> planner, clarify_gate -(stop)-> finalize
//   reviewer -(revise)-> researcher
//   approval_gate -(changes)-> executor, approval_gate -(reject)-> finalize
// clarify_gate stops for the human only when the planner asked something.
export const AGENT_NODES = [
  "planner",
  "clarify_gate",
  "researcher",
  "reviewer",
  "executor",
  "approval_gate",
  "sender",
  "finalize",
] as const;
export type AgentNodeId = (typeof AGENT_NODES)[number];

export type NodeState = "idle" | "skipped" | "active" | "done" | "waiting" | "failed";

const STATE_TEXT: Record<NodeState, string> = {
  idle: "Not started",
  skipped: "Not needed",
  active: "Running",
  done: "Done",
  waiting: "Waiting for you",
  failed: "Failed",
};

// The nodes are narrow, so they say "Waiting"; the caption has the full wording.
const NODE_TEXT: Record<NodeState, string> = {
  ...STATE_TEXT,
  done: "✓ Done",
  waiting: "Waiting",
  failed: "✕ Failed",
};

const STATE_CLASS: Record<NodeState, string> = {
  idle: "border-line bg-canvas text-muted",
  skipped: "border-line bg-canvas text-muted",
  active: "node-active border-accent bg-accent text-on-accent",
  done: "border-control bg-canvas text-ink",
  waiting: "border-accent bg-canvas text-ink ring-1 ring-accent",
  failed: "border-bad bg-canvas text-bad",
};

// Handles: left/right for the forward path, bottom for the two loops back, top for
// the reject and stop edges that go straight to the end.
type Port = "in" | "out" | "loop-in" | "loop-out" | "skip-in" | "skip-out";

interface EdgeSpec {
  source: AgentNodeId;
  target: AgentNodeId;
  label?: string;
  sourceHandle: Port;
  targetHandle: Port;
  /** How far above the nodes a "skip" edge runs, so that two of them stay apart. */
  offset?: number;
}

const EDGE_SPECS: EdgeSpec[] = [
  { source: "planner", target: "clarify_gate", sourceHandle: "out", targetHandle: "in" },
  { source: "clarify_gate", target: "planner", label: "answer", sourceHandle: "loop-out", targetHandle: "loop-in" },
  { source: "clarify_gate", target: "researcher", sourceHandle: "out", targetHandle: "in" },
  { source: "clarify_gate", target: "finalize", label: "stop", sourceHandle: "skip-out", targetHandle: "skip-in", offset: 40 },
  { source: "researcher", target: "reviewer", sourceHandle: "out", targetHandle: "in" },
  { source: "reviewer", target: "researcher", label: "revise", sourceHandle: "loop-out", targetHandle: "loop-in" },
  { source: "reviewer", target: "executor", sourceHandle: "out", targetHandle: "in" },
  { source: "executor", target: "approval_gate", sourceHandle: "out", targetHandle: "in" },
  { source: "approval_gate", target: "executor", label: "changes", sourceHandle: "loop-out", targetHandle: "loop-in" },
  { source: "approval_gate", target: "sender", sourceHandle: "out", targetHandle: "in" },
  { source: "approval_gate", target: "finalize", label: "reject", sourceHandle: "skip-out", targetHandle: "skip-in" },
  { source: "sender", target: "finalize", sourceHandle: "out", targetHandle: "in" },
];

const edgeId = (source: string, target: string) => `${source}->${target}`;
const EDGE_IDS = new Set(EDGE_SPECS.map((spec) => edgeId(spec.source, spec.target)));

const isAgentNode = (value: string | null): value is AgentNodeId =>
  value !== null && (AGENT_NODES as readonly string[]).includes(value);

interface GraphState {
  nodes: Record<AgentNodeId, NodeState>;
  /** Edges the run has gone along, and the last one. */
  traversed: Set<string>;
  lastEdge: string | null;
}

/** Each node's state and the path taken so far, from the event log alone. */
export function deriveGraphState(events: TaskEvent[]): GraphState {
  const nodes = Object.fromEntries(AGENT_NODES.map((id) => [id, "idle"])) as Record<AgentNodeId, NodeState>;
  const traversed = new Set<string>();
  let lastEdge: string | null = null;
  let previous: AgentNodeId | null = null;
  // The gate that asked last, for decisions that do not say which kind they answer.
  let gate: AgentNodeId = "approval_gate";
  const gateOf = (event: TaskEvent): AgentNodeId => {
    if (event.payload.kind === "clarification" || event.agent === "clarify_gate") return "clarify_gate";
    return event.payload.kind === "send_email" ? "approval_gate" : gate;
  };

  const visit = (node: AgentNodeId) => {
    // A replayed or redelivered start repeats the node; it is not a new step.
    if (previous !== null && previous !== node) {
      const id = edgeId(previous, node);
      if (EDGE_IDS.has(id)) {
        traversed.add(id);
        lastEdge = id;
      }
    }
    previous = node;
  };

  const settleActive = (to: NodeState) => {
    for (const id of AGENT_NODES) {
      if (nodes[id] === "active" || nodes[id] === "waiting") nodes[id] = to;
    }
  };

  for (const event of events) {
    switch (event.type) {
      case "agent.started":
        if (isAgentNode(event.agent)) {
          // The planner always hands over through the question gate, which logs nothing
          // when there is no question.
          if (event.agent === "researcher" && previous === "planner") {
            if (nodes.clarify_gate === "idle") nodes.clarify_gate = "skipped";
            visit("clarify_gate");
          }
          nodes[event.agent] = "active";
          visit(event.agent);
        }
        break;
      case "agent.completed":
        if (isAgentNode(event.agent)) nodes[event.agent] = "done";
        break;
      case "approval.requested":
        // Older events may not name a kind; only the send approval existed then.
        gate = event.payload.kind === "clarification" ? "clarify_gate" : "approval_gate";
        nodes[gate] = "waiting";
        visit(gate);
        break;
      case "approval.reopened":
        gate = gateOf(event);
        nodes[gate] = "waiting";
        visit(gate);
        break;
      case "approval.decided":
        nodes[gateOf(event)] = "done";
        break;
      case "task.failed":
        settleActive("failed");
        break;
      case "task.cancelled":
        settleActive("idle");
        break;
      case "task.completed":
      case "task.rejected":
        settleActive("done");
        break;
    }
  }
  return { nodes, traversed, lastEdge };
}

type AgentNodeData = { label: string; state: NodeState };
type AgentFlowNode = Node<AgentNodeData, "agent">;

const hiddenHandle = { opacity: 0, pointerEvents: "none" as const };

function AgentNode({ data }: NodeProps<AgentFlowNode>) {
  return (
    <div className={`w-24 rounded-lg border px-1 py-2.5 text-center leading-snug ${STATE_CLASS[data.state]}`}>
      <Handle id="in" type="target" position={Position.Left} isConnectable={false} style={hiddenHandle} />
      <Handle id="out" type="source" position={Position.Right} isConnectable={false} style={hiddenHandle} />
      <Handle id="loop-in" type="target" position={Position.Bottom} isConnectable={false} style={{ ...hiddenHandle, left: "30%" }} />
      <Handle id="loop-out" type="source" position={Position.Bottom} isConnectable={false} style={{ ...hiddenHandle, left: "70%" }} />
      <Handle id="skip-in" type="target" position={Position.Top} isConnectable={false} style={{ ...hiddenHandle, left: "30%" }} />
      <Handle id="skip-out" type="source" position={Position.Top} isConnectable={false} style={{ ...hiddenHandle, left: "70%" }} />
      <div className="text-[0.8125rem] font-medium">{data.label}</div>
      <div className="mt-0.5 text-xs">{NODE_TEXT[data.state]}</div>
    </div>
  );
}

const NODE_TYPES = { agent: AgentNode };
const COLUMN = 124;

export default function AgentGraph({ events }: { events: TaskEvent[] }) {
  const graph = useMemo(() => deriveGraphState(events), [events]);

  const nodes = useMemo<AgentFlowNode[]>(
    () =>
      AGENT_NODES.map((id, index) => ({
        id,
        type: "agent",
        position: { x: index * COLUMN, y: 0 },
        data: { label: AGENT_LABELS[id], state: graph.nodes[id] },
        draggable: false,
        selectable: false,
        focusable: false,
      })),
    [graph],
  );

  const edges = useMemo<Edge[]>(
    () =>
      EDGE_SPECS.map((spec) => {
        const id = edgeId(spec.source, spec.target);
        const taken = graph.traversed.has(id);
        const current = id === graph.lastEdge && graph.nodes[spec.target] === "active";
        const color = current ? "var(--accent)" : taken ? "var(--ink)" : "var(--control)";
        return {
          id,
          source: spec.source,
          target: spec.target,
          sourceHandle: spec.sourceHandle,
          targetHandle: spec.targetHandle,
          type: spec.sourceHandle === "out" ? "default" : "smoothstep",
          ...(spec.offset ? { pathOptions: { offset: spec.offset } } : {}),
          label: spec.label,
          animated: current,
          focusable: false,
          selectable: false,
          style: { stroke: color, strokeWidth: taken ? 1.5 : 1 },
          markerEnd: { type: MarkerType.ArrowClosed, color },
          labelStyle: { fontSize: 12, fill: "var(--muted)" },
          labelBgStyle: { fill: "var(--canvas)" },
        };
      }),
    [graph],
  );

  return (
    <figure>
      <figcaption className="sr-only">
        Agent progress:{" "}
        {AGENT_NODES.map((id) => `${AGENT_LABELS[id]}, ${STATE_TEXT[graph.nodes[id]]}`).join("; ")}.
      </figcaption>
      <div className="agent-graph overflow-x-auto">
        <div className="h-44 min-w-[56rem]">
          <ReactFlow
            nodes={nodes}
            edges={edges}
            nodeTypes={NODE_TYPES}
            fitView
            fitViewOptions={{ padding: 0.02, maxZoom: 1 }}
            nodesDraggable={false}
            nodesConnectable={false}
            nodesFocusable={false}
            edgesFocusable={false}
            elementsSelectable={false}
            panOnDrag={false}
            zoomOnScroll={false}
            zoomOnPinch={false}
            zoomOnDoubleClick={false}
            preventScrolling={false}
          />
        </div>
      </div>
    </figure>
  );
}
