from typing import TypedDict


class AgentState(TypedDict, total=False):
    requirement: str
    plan: str
    risk: str
    approved: bool
    result: str
