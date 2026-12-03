"""Bedrock provider (optional AWS path): factory wiring plus a signed Converse round trip.

No AWS account is touched. boto3 signs and sends real HTTP requests to a local stand-in server, which
proves our wiring, request shape and response parsing. Real IAM/model-access behaviour is NOT covered.
"""

import sys
from urllib.parse import unquote

import pytest
from langchain_core.messages import HumanMessage

from ent_agent.config import Settings
from ent_agent.llm import get_llm
from tests.conftest import last_text, run
from tests.fake_servers import FakeServer, bedrock_reply

pytest.importorskip("langchain_aws")
MODEL = "anthropic.claude-3-5-sonnet-20241022-v2:0"
JSON = "application/json"


@pytest.fixture(autouse=True)
def _fake_aws_env(monkeypatch):
    # Dummy credentials via the standard chain, exactly how a task role would supply real ones.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDTESTONLY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def _settings(tmp_path, url=None, **kw):
    return Settings(
        env="test",
        llm_model=f"bedrock:{MODEL}",
        aws_region="us-east-1",
        bedrock_endpoint_url=url,
        audit_log_path=str(tmp_path / "audit.jsonl"),
        kill_switch_file=str(tmp_path / ".kill"),
        rate_limit_per_minute=1000,
        **kw,
    )


def test_factory_builds_chat_bedrock_converse(tmp_path):
    from langchain_aws import ChatBedrockConverse

    llm = get_llm(_settings(tmp_path))
    assert isinstance(llm, ChatBedrockConverse)
    assert (llm.model_id, llm.region_name, llm.temperature) == (MODEL, "us-east-1", 0)


def test_region_is_required(tmp_path):
    with pytest.raises(ValueError, match="AGENT_AWS_REGION"):
        Settings(env="test", llm_model=f"bedrock:{MODEL}")


def test_missing_package_gives_an_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "langchain_aws", None)
    with pytest.raises(RuntimeError, match=r"pip install '\.\[bedrock\]'"):
        get_llm(_settings(tmp_path))


def test_no_credentials_are_ever_taken_from_settings():
    assert not any("key" in n or "secret" in n for n in Settings.model_fields if n.startswith(("aws", "bedrock")))


def test_converse_round_trip_is_signed_and_parsed(tmp_path):
    with FakeServer(lambda p, b: (200, bedrock_reply("Hello from Bedrock"), JSON)) as srv:
        out = get_llm(_settings(tmp_path, srv.url)).invoke([HumanMessage(content="hi")])
    assert out.content == "Hello from Bedrock"
    assert out.usage_metadata["total_tokens"] == 20
    path, body, headers = srv.requests[0]
    assert unquote(path) == f"/model/{MODEL}/converse"
    assert body["inferenceConfig"]["temperature"] == 0
    auth = headers.get("Authorization", "")
    assert auth.startswith("AWS4-HMAC-SHA256") and "Credential=AKIDTESTONLY/" in auth and "/us-east-1/bedrock/" in auth


def test_tool_use_is_parsed(tmp_path):
    from ent_agent.tools.registry import langchain_tools

    reply = bedrock_reply(tool_uses=[("tu_1", "get_order_status", {"order_id": "ORD-1001"})])
    with FakeServer(lambda p, b: (200, reply, JSON)) as srv:
        out = get_llm(_settings(tmp_path, srv.url)).bind_tools(langchain_tools()).invoke([HumanMessage(content="x")])
        names = [t["toolSpec"]["name"] for t in srv.requests[0][1]["toolConfig"]["tools"]]
    assert out.tool_calls[0]["name"] == "get_order_status" and out.tool_calls[0]["args"] == {"order_id": "ORD-1001"}
    assert "issue_refund" in names


def test_whole_agent_graph_runs_on_bedrock(tmp_path, services, audit):
    from langgraph.checkpoint.memory import InMemorySaver

    from ent_agent.graph.builder import build_graph

    def handler(_path, body):
        had_result = any("toolResult" in c for m in body["messages"] for c in m["content"])
        if had_result:
            return 200, bedrock_reply("Order ORD-1001 is delivered."), JSON
        return 200, bedrock_reply(tool_uses=[("tu_1", "get_order_status", {"order_id": "ORD-1001"})]), JSON

    with FakeServer(handler) as srv:
        graph = build_graph(_settings(tmp_path, srv.url), services, audit, InMemorySaver())
        _, st = run(graph, "status of ORD-1001?")
    assert last_text(st) == "Order ORD-1001 is delivered." and len(srv.requests) == 2


def test_throttling_fails_closed_without_leaking_details(tmp_path, services, audit):
    from langgraph.checkpoint.memory import InMemorySaver

    from ent_agent.graph.builder import build_graph
    from ent_agent.graph.prompts import UNAVAILABLE

    body = b'{"message":"Too many requests for account 123456789012"}'
    with FakeServer(lambda p, b: (429, body, JSON)) as srv:
        graph = build_graph(_settings(tmp_path, srv.url), services, audit, InMemorySaver())
        _, st = run(graph, "status of ORD-1001?")
    assert last_text(st) == UNAVAILABLE and st.values["blocked"] == "llm_error"
    assert "123456789012" not in str(st.values["messages"])
