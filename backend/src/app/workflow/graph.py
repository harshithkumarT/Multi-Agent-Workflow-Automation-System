"""The workflow graph, fixed in code.

planner -> researcher -> reviewer -(approve)-> executor -> approval_gate -> sender -> finalize
              ^-----(revise, max 2)--'          ^--(changes, max 3)--'  '-(reject)-> finalize
"""

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.workflow.nodes import (
    approval_gate,
    executor,
    finalize,
    planner,
    researcher,
    reviewer,
    route_after_gate,
    route_after_review,
)
from app.workflow.state import WorkflowState


def sender(state: WorkflowState) -> dict:
    """Placeholder until the real sender exists; it sends nothing."""
    return {"send_result": {"stub": True}}


def build_graph(checkpointer: BaseCheckpointSaver) -> CompiledStateGraph:
    graph = StateGraph(WorkflowState)
    graph.add_node("planner", planner)
    graph.add_node("researcher", researcher)
    graph.add_node("reviewer", reviewer)
    graph.add_node("executor", executor)
    graph.add_node("approval_gate", approval_gate)
    graph.add_node("sender", sender)
    graph.add_node("finalize", finalize)

    graph.add_edge(START, "planner")
    graph.add_edge("planner", "researcher")
    graph.add_edge("researcher", "reviewer")
    graph.add_conditional_edges("reviewer", route_after_review, ["researcher", "executor"])
    graph.add_edge("executor", "approval_gate")
    graph.add_conditional_edges(
        "approval_gate", route_after_gate, ["sender", "executor", "finalize"]
    )
    graph.add_edge("sender", "finalize")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer)
