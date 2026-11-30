from uuid import uuid4

from fastapi import APIRouter, HTTPException
from langgraph.types import Command
from pydantic import BaseModel, Field

from coding_agent.graph.workflow import graph

router = APIRouter()
# Demo only. Replace with persistent, authenticated task storage.
tasks: dict[str, str] = {}


class TaskRequest(BaseModel):
    requirement: str = Field(min_length=3)


class ApprovalRequest(BaseModel):
    approved: bool


@router.post("/tasks")
def create_task(request: TaskRequest):
    task_id = str(uuid4())
    thread_id = str(uuid4())
    tasks[task_id] = thread_id
    config = {"configurable": {"thread_id": thread_id}}
    result = graph.invoke({"requirement": request.requirement}, config=config)
    return {"task_id": task_id, "thread_id": thread_id, "state": result}


@router.get("/tasks/{task_id}")
def get_task(task_id: str):
    if task_id not in tasks:
        raise HTTPException(404, "Task not found")
    config = {"configurable": {"thread_id": tasks[task_id]}}
    snapshot = graph.get_state(config)
    return {"task_id": task_id, "state": snapshot.values, "pending": list(snapshot.next)}


@router.post("/tasks/{task_id}/approve")
def approve(task_id: str, request: ApprovalRequest):
    if task_id not in tasks:
        raise HTTPException(404, "Task not found")
    config = {"configurable": {"thread_id": tasks[task_id]}}
    snapshot = graph.get_state(config)
    if "approval" not in snapshot.next:
        raise HTTPException(409, "Task is not awaiting approval")
    result = graph.invoke(Command(resume={"approved": request.approved}), config=config)
    return {"task_id": task_id, "state": result}
