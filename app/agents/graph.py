import json
import time
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.agents.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor, tool_result_for_llm
from app.services.llm import LLMService


class AgentState(TypedDict, total=False):
    messages: list[dict[str, Any]]
    steps: list[dict[str, Any]]
    model_id: str | None
    model_used: str
    total_tokens: int
    outputs: int
    artifacts: list[dict[str, Any]]
    iteration: int
    tool_calls_queue: list[dict[str, Any]]
    pending_approval: dict[str, Any] | None
    final: str | None
    error: str | None


def normalize_tool_calls(raw_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for call in raw_calls:
        fn = call.get("function", {}) if isinstance(call, dict) else {}
        name = fn.get("name") or call.get("name")
        arguments = fn.get("arguments", call.get("arguments", {}))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError:
                arguments = {"_raw": arguments}
        if not isinstance(arguments, dict):
            arguments = {"_value": arguments}
        if name:
            normalized.append({"name": name, "arguments": arguments})
    return normalized


def build_agent_graph(
    llm: LLMService,
    executor: ToolExecutor,
    ctx: ToolContext,
    max_steps: int = 6,
    max_tokens: int = 6000,
    user_id: Any = None,
    conversation_id: Any = None,
    max_tokens_per_step: int = 1024,
):
    async def plan(state: AgentState) -> dict[str, Any]:
        steps = list(state.get("steps", []))
        iteration = state.get("iteration", 0)
        if iteration >= max_steps:
            steps.append({"type": "limit", "message": f"Stopped after {max_steps} agent steps"})
            return {"final": "I reached the step limit for one request. Please ask a narrower follow-up.", "steps": steps, "pending_approval": None}
        started = time.monotonic()
        reply = await llm.chat(
            "chat",
            state["messages"],
            model_id=state.get("model_id"),
            tools=TOOL_SCHEMAS,
            max_tokens=max_tokens_per_step,
            user_id=user_id,
            conversation_id=conversation_id,
            kind="agent",
        )
        tokens = state.get("total_tokens", 0) + reply.prompt_tokens + reply.completion_tokens
        calls = normalize_tool_calls(reply.tool_calls)
        step = {
            "type": "llm",
            "step": iteration + 1,
            "model": reply.model_id,
            "content": reply.content[:4000],
            "tool_calls": [{"name": c["name"], "arguments": c["arguments"]} for c in calls],
            "prompt_tokens": reply.prompt_tokens,
            "completion_tokens": reply.completion_tokens,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
        steps.append(step)
        messages = list(state["messages"])
        update: dict[str, Any] = {
            "steps": steps,
            "messages": messages,
            "model_used": reply.model_id,
            "total_tokens": tokens,
            "iteration": iteration + 1,
        }
        if tokens > max_tokens:
            steps.append({"type": "limit", "message": f"Token budget {max_tokens} reached"})
            update["final"] = reply.content or "I stopped because this request reached the token budget."
            update["pending_approval"] = None
            return update
        if not calls:
            update["final"] = reply.content
            update["pending_approval"] = None
            update["tool_calls_queue"] = []
            return update

        approval_call = next((c for c in calls if executor.requires_approval(c["name"])), None)
        if approval_call is not None:
            # Keep only the call that needs approval so every assistant tool_call has a matching result.
            messages.append({
                "role": "assistant",
                "content": reply.content or "",
                "tool_calls": [{"function": {"name": approval_call["name"], "arguments": approval_call["arguments"]}}],
            })
            update["messages"] = messages
            update["pending_approval"] = {
                "tool": approval_call["name"],
                "arguments": approval_call["arguments"],
                "reason": "Video generation uses the shared GPU for several minutes.",
                "requested_at": time.time(),
            }
            update["final"] = None
            return update

        messages.append({
            "role": "assistant",
            "content": reply.content or "",
            "tool_calls": [{"function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls],
        })
        update["messages"] = messages
        update["tool_calls_queue"] = calls
        update["pending_approval"] = None
        return update

    async def act(state: AgentState) -> dict[str, Any]:
        messages = list(state["messages"])
        steps = list(state.get("steps", []))
        queue = state.get("tool_calls_queue", [])[:3]
        for call in queue:
            started = time.monotonic()
            result = await executor.execute(call["name"], call["arguments"], ctx)
            messages.append({"role": "tool", "tool_name": call["name"], "content": tool_result_for_llm(result)})
            step_result = dict(result)
            step_result.pop("_latency_ms", None)
            steps.append({
                "type": "tool",
                "name": call["name"],
                "arguments": call["arguments"],
                "ok": bool(result.get("ok", True)),
                "result": step_result,
                "latency_ms": int((time.monotonic() - started) * 1000),
            })
        return {
            "messages": messages,
            "steps": steps,
            "tool_calls_queue": [],
            "outputs": ctx.outputs_used,
            "artifacts": list(ctx.artifacts),
        }

    def route_after_plan(state: AgentState) -> str:
        if state.get("pending_approval"):
            return "approval"
        if state.get("final") is not None:
            return END
        if state.get("tool_calls_queue"):
            return "act"
        return END

    async def approval(state: AgentState) -> dict[str, Any]:
        return {}

    graph = StateGraph(AgentState)
    graph.add_node("plan", plan)
    graph.add_node("act", act)
    graph.add_node("approval", approval)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", route_after_plan, {"act": "act", "approval": "approval", END: END})
    graph.add_edge("act", "plan")
    graph.add_edge("approval", END)
    return graph.compile()


async def run_agent_graph(compiled: Any, state: AgentState, max_steps: int) -> AgentState:
    return await compiled.ainvoke(state, config={"recursion_limit": max(25, max_steps * 3 + 5)})
