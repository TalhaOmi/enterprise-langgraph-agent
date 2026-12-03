"""Ollama provider: factory wiring plus real-client round trips against a local stand-in server."""

import sys

import pytest
from langchain_core.messages import HumanMessage

from ent_agent.config import Settings
from ent_agent.llm import get_llm
from tests.conftest import last_text, run
from tests.fake_servers import FakeServer, ollama_reply

pytest.importorskip("langchain_ollama")
NDJSON = "application/x-ndjson"


def _settings(tmp_path, url="http://localhost:11434", **kw):
    return Settings(
        env="test",
        llm_model="ollama:llama3.1",
        ollama_base_url=url,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        kill_switch_file=str(tmp_path / ".kill"),
        rate_limit_per_minute=1000,
        **kw,
    )


def test_factory_builds_chat_ollama_with_our_settings(tmp_path):
    from langchain_ollama import ChatOllama

    llm = get_llm(_settings(tmp_path, "http://ollama.internal:11434"))
    assert isinstance(llm, ChatOllama)
    assert (llm.model, llm.base_url, llm.temperature) == ("llama3.1", "http://ollama.internal:11434", 0)


def test_missing_package_gives_an_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "langchain_ollama", None)  # makes the import raise ImportError
    with pytest.raises(RuntimeError, match=r"pip install '\.\[ollama\]'"):
        get_llm(_settings(tmp_path))


def test_model_name_is_required_and_url_must_be_http(tmp_path):
    with pytest.raises(ValueError, match="needs a model name"):
        Settings(env="test", llm_model="ollama:")
    with pytest.raises(ValueError, match="OLLAMA_BASE_URL"):
        Settings(env="test", llm_model="ollama:x", ollama_base_url="file:///etc/passwd")


def test_plain_text_round_trip_over_http(tmp_path):
    with FakeServer(lambda p, b: (200, ollama_reply("Hello from the local model"), NDJSON)) as srv:
        llm = get_llm(_settings(tmp_path, srv.url))
        out = llm.invoke([HumanMessage(content="hi")])
    assert out.content == "Hello from the local model"
    assert out.usage_metadata["total_tokens"] == 18  # 11 prompt + 7 completion, read from the response
    path, body, _ = srv.requests[0]
    assert path == "/api/chat" and body["model"] == "llama3.1"
    assert body["options"]["temperature"] == 0  # deterministic-ish by design


def test_tool_call_is_parsed(tmp_path):
    args = {"order_id": "ORD-1001"}
    with FakeServer(lambda p, b: (200, ollama_reply(tool_calls=[("get_order_status", args)]), NDJSON)) as srv:
        from ent_agent.tools.registry import langchain_tools

        out = get_llm(_settings(tmp_path, srv.url)).bind_tools(langchain_tools()).invoke([HumanMessage(content="x")])
        sent_tools = [t["function"]["name"] for t in srv.requests[0][1]["tools"]]
    assert out.tool_calls[0]["name"] == "get_order_status" and out.tool_calls[0]["args"] == args
    assert "issue_refund" in sent_tools  # the model is shown the tool schemas


def test_whole_agent_graph_runs_on_ollama(tmp_path, services, audit):
    """Tool call -> guarded tool run -> final answer, with every guardrail still in the path."""
    from langgraph.checkpoint.memory import InMemorySaver

    from ent_agent.graph.builder import build_graph

    def handler(_path, body):
        if any(m["role"] == "tool" for m in body["messages"]):
            return 200, ollama_reply("Order ORD-1001 is delivered."), NDJSON
        return 200, ollama_reply(tool_calls=[("get_order_status", {"order_id": "ORD-1001"})]), NDJSON

    with FakeServer(handler) as srv:
        s = _settings(tmp_path, srv.url)
        graph = build_graph(s, services, audit, InMemorySaver())
        _, st = run(graph, "status of ORD-1001?")
    assert last_text(st) == "Order ORD-1001 is delivered."
    assert len(srv.requests) == 2
    events = [e for e in open(s.audit_log_path).read().splitlines() if '"llm_call"' in e]
    assert len(events) == 2


def test_provider_outage_fails_closed_without_leaking_details(tmp_path, services, audit):
    from langgraph.checkpoint.memory import InMemorySaver

    from ent_agent.graph.builder import build_graph
    from ent_agent.graph.prompts import UNAVAILABLE

    with FakeServer(lambda p, b: (500, b'{"error":"CUDA OOM at /secret/path"}', "application/json")) as srv:
        graph = build_graph(_settings(tmp_path, srv.url), services, audit, InMemorySaver())
        _, st = run(graph, "status of ORD-1001?")
    assert last_text(st) == UNAVAILABLE and st.values["blocked"] == "llm_error"
    assert "CUDA" not in str(st.values["messages"])


def test_unreachable_server_fails_closed(tmp_path, services, audit):
    from langgraph.checkpoint.memory import InMemorySaver

    from ent_agent.graph.builder import build_graph

    graph = build_graph(_settings(tmp_path, "http://127.0.0.1:9"), services, audit, InMemorySaver())  # nothing listens
    _, st = run(graph, "status of ORD-1001?")
    assert st.values["blocked"] == "llm_error"
