"""
The agent team as a LangGraph graph. LangChain supplies the message types and the chat model interface.

Planner or Booking asks the model what to do. "tools" runs what it asked for, and is also where one agent
hands over to the other. "review" checks the finished answer, and may send it back once for correction.
"""

import json
import operator
import re
import time
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Dict, List, Sequence, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime

from app.agent.event_tools import EventTools
from app.agent.team import BOOKING, HAND_OVER, PLANNER, Specialist, other
from app.core.cloud_llm import ModelUnavailable
from app.core.event_db import today_in_india

MAX_STEPS = 8  # model calls in one reply
MAX_HANDOVERS = 2
CALL_SECONDS = 10

TEAM = {agent.name: agent for agent in (PLANNER, BOOKING)}
CLAIMS_DONE = re.compile(
    r"\b(?:hold|holds|reservation|booking|tickets?|seats?|cancellation)\b[^.\n]{0,25}\b(?:placed|confirmed|reserved|booked|completed|sent)\b"
    r"|\b(?:I(?:'|’)?ve|I have|successfully)\s+(?:now\s+)?(?:placed|reserved|booked|held|cancelled|canceled)\b", re.IGNORECASE)
APPROVAL_REMINDER = "Nothing changes until you press **Approve** below."


# ---- LangChain model ----

def _to_api(message: BaseMessage) -> Dict[str, Any]:
    if isinstance(message, ToolMessage):
        return {"role": "tool", "tool_call_id": message.tool_call_id, "content": message.content}
    if isinstance(message, AIMessage):
        calls = message.additional_kwargs.get("tool_calls")
        # Tool calls are echoed back unchanged: Gemini needs its extra fields returned.
        return {"role": "assistant", "content": message.content, **({"tool_calls": calls} if calls else {})}
    return {"role": "system" if isinstance(message, SystemMessage) else "user", "content": message.content}


class TeamChatModel(BaseChatModel):
    """LangChain chat model over our Groq, Gemini and Ollama client, which knows their limits and error messages."""

    client: Any

    @property
    def _llm_type(self) -> str:
        return "chartbot"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any):
        return self.bind(tools=[t if isinstance(t, dict) else convert_to_openai_tool(t) for t in tools], **kwargs)

    def _generate(self, messages: List[BaseMessage], stop=None, run_manager=None, *, tools=(), timeout=CALL_SECONDS,
                  **kwargs: Any) -> ChatResult:
        reply = self.client.chat([_to_api(m) for m in messages], list(tools), timeout=timeout)
        calls = reply.get("tool_calls") or []
        message = AIMessage(content=reply.get("content") or "", additional_kwargs={"tool_calls": calls} if calls else {})
        return ChatResult(generations=[ChatGeneration(message=message)])


# ---- Graph ----

class TeamState(TypedDict, total=False):
    messages: Annotated[List[AnyMessage], add_messages]
    active: str
    agents: Annotated[List[str], operator.add]  # who worked on this reply, in order
    evidence: Annotated[List[str], operator.add]  # text that prices in the answer may come from
    model_calls: int
    corrected: bool
    unsupported: List[str]
    answer: str
    finished: bool


@dataclass
class TeamContext:
    """What one reply needs. It is passed at run time, so conversations never share it."""
    client: Any
    tools: EventTools
    deadline: float


def today_label() -> str:
    today = today_in_india()
    return f"{date.fromisoformat(today):%A}, {today}"


def unsupported_prices(reply: str, evidence: List[str]) -> List[str]:
    """Rupee amounts in a reply that appear in no tool result, user message or earlier answer."""
    known = {int(float(n)) for text in evidence for n in re.findall(r"\d+(?:\.\d+)?", re.sub(r"(?<=\d),(?=\d)", "", text))}
    found = re.findall(r"₹\s*(\d[\d,]*)", reply)
    return list(dict.fromkeys(f"₹{n.rstrip(',')}" for n in found if int(n.replace(",", "")) not in known))


def _agent_node(agent: Specialist):
    def ask_model(state: TeamState, runtime: Runtime[TeamContext]) -> TeamState:
        remaining = runtime.context.deadline - time.monotonic()
        used = state.get("model_calls", 0)
        if used >= MAX_STEPS or remaining <= 1:
            raise ModelUnavailable("no answer within the step or time limit", "took too long to answer")
        model = TeamChatModel(client=runtime.context.client).bind_tools(agent.schemas(), timeout=min(CALL_SECONDS, remaining))
        reply = model.invoke([SystemMessage(agent.prompt(today_label())), *state["messages"]])
        return {"messages": [reply], "model_calls": used + 1}
    return ask_model


def run_tools(state: TeamState, runtime: Runtime[TeamContext]) -> TeamState:
    """Run the requested tools. An agent can only use its own, whatever the model asks for."""
    active, tools = TEAM[state["active"]], runtime.context.tools
    joined: List[str] = []
    results: List[AnyMessage] = []
    for call in state["messages"][-1].additional_kwargs["tool_calls"]:
        function = call.get("function") or {}
        name = function.get("name", "")
        if name == HAND_OVER and len(state["agents"]) + len(joined) <= MAX_HANDOVERS:
            active = other(active)
            joined.append(active.name)
            output = {"status": f"You are now the {active.name} agent. Carry on with the user's request."}
        elif name == HAND_OVER:
            output = {"error": "Already handed over. Answer with what you have, or ask the user one question."}
        elif name not in active.tools:
            output = {"error": f"The {active.name} agent has no tool '{name}'."}
        else:
            output = tools.run(name, function.get("arguments", ""))
        results.append(ToolMessage(json.dumps(output, ensure_ascii=False), tool_call_id=call.get("id") or ""))
    return {"messages": results, "evidence": [m.content for m in results], "active": active.name, "agents": joined,
            "finished": bool(tools.order or tools.question)}


def review(state: TeamState, runtime: Runtime[TeamContext]) -> TeamState:
    """Check prices and wording before the user sees the answer."""
    text, proposals = state["messages"][-1].content.strip(), runtime.context.tools.proposals
    if not text:
        raise ModelUnavailable("empty reply")
    # Drafts are not evidence, so an invented price cannot vouch for itself.
    unsupported = unsupported_prices(text, state["evidence"])
    if unsupported and not state.get("corrected"):
        return {"corrected": True, "messages": [HumanMessage(
            f"Check your last reply: {', '.join(unsupported)} did not come from a tool result. "
            "Use the tools to confirm, then give the full corrected answer without mentioning this check.")]}
    text = re.sub(r"\s*\(?\btier[ _]?id\b:?\s*\d+\)?", "", text, flags=re.IGNORECASE)
    if proposals and CLAIMS_DONE.search(text):
        text = f"**Ready for your approval:** {'; '.join(p['description'] for p in proposals)}.\n\n{APPROVAL_REMINDER}"
    return {"answer": text, "unsupported": unsupported, "finished": True}


def _after_agent(state: TeamState) -> str:
    return "tools" if state["messages"][-1].additional_kwargs.get("tool_calls") else "review"


def _next_agent_or_end(state: TeamState) -> str:
    return END if state.get("finished") else state["active"]


def build_graph():
    graph = StateGraph(TeamState, context_schema=TeamContext)
    for agent in TEAM.values():
        graph.add_node(agent.name, _agent_node(agent))
        graph.add_conditional_edges(agent.name, _after_agent, ["tools", "review"])
    graph.add_node("tools", run_tools)
    graph.add_node("review", review)
    graph.add_conditional_edges(START, lambda state: state["active"], list(TEAM))
    for node in ("tools", "review"):
        graph.add_conditional_edges(node, _next_agent_or_end, [*TEAM, END])
    return graph.compile()


TEAM_GRAPH = build_graph()


def run_team(client: Any, tools: EventTools, history: List[Dict[str, str]], question: str,
             first: Specialist, deadline: float) -> TeamState:
    """Answer one message. Raises ModelUnavailable if the model fails or runs out of time."""
    past = [(AIMessage if m["role"] == "assistant" else HumanMessage)(m["content"]) for m in history]
    messages = [*past, HumanMessage(question)]
    return TEAM_GRAPH.invoke(
        {"messages": messages, "evidence": [m.content for m in messages], "active": first.name, "agents": [first.name]},
        context=TeamContext(client, tools, deadline),
        config={"recursion_limit": 2 * MAX_STEPS + 2},  # each model call is followed by tools or a review
    )
