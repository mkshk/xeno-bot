from typing import Annotated

from langchain_core.messages import BaseMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict

from app.services.model_gateway import gateway


class AgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    next: str


@tool
async def generate_text(prompt: str, model: str = "qwen3:4b") -> str:
    """Generate text using a chat model."""
    result = await gateway.generate_text(model_id=model, prompt=prompt)
    return result.get("response", "")


@tool
async def analyze_image(prompt: str, image_path: str, model: str = "gemma3:4b") -> str:
    """Analyze an image using a vision model."""
    with open(image_path, "rb") as f:
        image_bytes = f.read()
    result = await gateway.analyze_image(model_id=model, image_bytes=image_bytes, prompt=prompt)
    return result.get("response", "")


@tool
async def generate_embedding(text: str, model: str = "nomic-embed-text") -> list[float]:
    """Generate an embedding for text."""
    return await gateway.generate_embedding(model_id=model, text=text)


@tool
async def generate_image(
    prompt: str,
    model: str = "stable-diffusion-v1-5/stable-diffusion-v1-5",
    steps: int = 20,
    width: int = 512,
    height: int = 512,
) -> str:
    """Generate an image using a diffusion model."""
    result = await gateway.generate_image(
        model_id=model,
        prompt=prompt,
        steps=steps,
        width=width,
        height=height,
    )
    return f"Image saved to: {result['path']}"


tools = [generate_text, analyze_image, generate_embedding, generate_image]


def supervisor_node(state: AgentState) -> AgentState:
    """Route the request to the appropriate tool."""
    last_message = state["messages"][-1]
    content = last_message.content.lower()

    if "image" in content and "generate" in content:
        state["next"] = "generate_image"
    elif "image" in content and ("analyze" in content or "describe" in content):
        state["next"] = "analyze_image"
    elif "embed" in content:
        state["next"] = "generate_embedding"
    else:
        state["next"] = "generate_text"

    return state


async def tool_node(state: AgentState) -> AgentState:
    """Execute the selected tool."""
    tool_name = state["next"]
    last_message = state["messages"][-1]
    prompt = last_message.content

    if tool_name == "generate_text":
        response = await generate_text.ainvoke({"prompt": prompt})
    elif tool_name == "analyze_image":
        response = await analyze_image.ainvoke({"prompt": prompt, "image_path": "/tmp/test.png"})
    elif tool_name == "generate_embedding":
        response = await generate_embedding.ainvoke({"text": prompt})
    elif tool_name == "generate_image":
        response = await generate_image.ainvoke({"prompt": prompt})
    else:
        response = "Unknown tool"

    state["messages"].append(HumanMessage(content=response))
    state["next"] = END
    return state


def create_supervisor_graph():
    """Create the supervisor agent graph."""
    workflow = StateGraph(AgentState)

    workflow.add_node("supervisor", supervisor_node)
    workflow.add_node("tool_executor", tool_node)

    workflow.add_edge(START, "supervisor")
    workflow.add_conditional_edges(
        "supervisor",
        lambda state: state["next"],
        {
            "generate_text": "tool_executor",
            "analyze_image": "tool_executor",
            "generate_embedding": "tool_executor",
            "generate_image": "tool_executor",
            END: END,
        },
    )
    workflow.add_edge("tool_executor", END)

    return workflow.compile()
