"""Tiny in-process HTTP servers that speak just enough of a provider's wire protocol.

The real client libraries (ollama, boto3/langchain-aws) talk to these over real sockets, so the
tests exercise request building, signing, streaming and response parsing, not just our wrapper.
They do NOT prove the real services behave the same; see docs/DEPLOY.md for what is verified.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# handler(path, request_json) -> (status, body_bytes, content_type)
Handler = Callable[[str, dict], tuple[int, bytes, str]]


class FakeServer:
    def __init__(self, handler: Handler):
        self.requests: list[tuple[str, dict, dict]] = []  # (path, json body, headers)
        outer = self

        class _H(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                body = json.loads(raw or b"{}")
                outer.requests.append((self.path, body, dict(self.headers)))
                status, data, ctype = handler(self.path, body)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_: object) -> None:  # keep test output quiet
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> FakeServer:
        self._t.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._srv.shutdown()
        self._srv.server_close()


# --- Ollama: POST /api/chat, newline-delimited JSON ----------------------------------------


def ollama_reply(text: str = "", tool_calls: list[dict] | None = None) -> bytes:
    msg: dict = {"role": "assistant", "content": text}
    if tool_calls:
        msg["tool_calls"] = [{"function": {"name": n, "arguments": a}} for n, a in tool_calls]
    base = {"model": "test", "created_at": "2026-01-01T00:00:00Z"}
    done = {
        **base,
        "message": {"role": "assistant", "content": ""},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 11,
        "eval_count": 7,
    }
    lines = [{**base, "message": msg, "done": False}, done]
    return ("\n".join(json.dumps(x) for x in lines) + "\n").encode()


# --- Bedrock: POST /model/<id>/converse, plain JSON ----------------------------------------


def bedrock_reply(text: str = "", tool_uses: list[tuple[str, str, dict]] | None = None) -> bytes:
    content: list[dict] = [{"text": text}] if text else []
    for tool_id, name, args in tool_uses or []:
        content.append({"toolUse": {"toolUseId": tool_id, "name": name, "input": args}})
    return json.dumps(
        {
            "output": {"message": {"role": "assistant", "content": content}},
            "stopReason": "tool_use" if tool_uses else "end_turn",
            "usage": {"inputTokens": 12, "outputTokens": 8, "totalTokens": 20},
            "metrics": {"latencyMs": 3},
        }
    ).encode()
