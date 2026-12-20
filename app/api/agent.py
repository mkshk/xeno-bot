from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.agents import create_supervisor_graph
from langchain_core.messages import HumanMessage

router = APIRouter()

graph = create_supervisor_graph()


class AgentRequest(BaseModel):
    message: str


@router.post("/agent/chat")
async def agent_chat(request: AgentRequest):
    try:
        result = await graph.ainvoke(
            {"messages": [HumanMessage(content=request.message)], "next": ""}
        )
        response = result["messages"][-1].content
        return {"response": response}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
