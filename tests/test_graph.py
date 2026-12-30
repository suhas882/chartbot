import json
import threading

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.agent.graph import MAX_STEPS, TEAM_GRAPH, TeamChatModel
from tests.test_agent import ScriptedModel, call, demo_day, make_agent, say  # noqa: F401 (demo_day is a fixture)


def test_graph_shape():
    drawn = TEAM_GRAPH.get_graph()
    assert set(drawn.nodes) == {"__start__", "Planner", "Booking", "tools", "review", "__end__"}
    edges = {(e.source, e.target) for e in drawn.edges}
    assert {("tools", "Planner"), ("tools", "Booking"), ("review", "__end__")} <= edges
    assert ("Planner", "__end__") not in edges  # every answer is reviewed


def test_chat_model_keeps_provider_fields_on_tool_calls():
    asked = call("search_events", city="Goa")
    asked["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": "abc"}}
    client = ScriptedModel(asked, say("Done."))
    model = TeamChatModel(client=client).bind_tools([{"type": "function"}])
    first = model.invoke([SystemMessage("s"), HumanMessage("q")])
    assert first.tool_calls[0]["name"] == "search_events" and first.tool_calls[0]["args"] == {"city": "Goa"}
    assert model.invoke([HumanMessage("q"), first, ToolMessage("{}", tool_call_id="c1")]).content == "Done."
    assert client.requests[-1][1]["tool_calls"] == asked["tool_calls"]
    assert [m["role"] for m in client.requests[0]] == ["system", "user"]


def test_malformed_arguments_do_not_break_the_reply():
    broken = call("search_events")
    broken["tool_calls"][0]["function"]["arguments"] = "{not json"
    agent, model = make_agent(broken, say("Sorry, let me try again."))
    assert agent.respond("What is on?", "c")["response"] == "Sorry, let me try again."
    assert "error" in json.loads(model.requests[-1][-1]["content"])


def test_the_step_limit_is_reached_before_the_graph_limit():
    agent, model = make_agent(call("search_events"))
    reply = agent.respond("Tickets for Neon Nights", "c")
    assert len(model.requests) == MAX_STEPS and "took too long" in reply["notice"]


def test_conversations_running_together_stay_separate():
    class Echo(ScriptedModel):
        def chat(self, messages, tools, timeout):
            return say(messages[-1]["content"])

    agent, _ = make_agent(say("unused"))
    agent.clients = [Echo(say(""))]
    replies = {}
    threads = [threading.Thread(target=lambda n=n: replies.update({n: agent.respond(f"Question {n}", f"c{n}")["response"]})) for n in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert replies == {n: f"Question {n}" for n in range(8)}
