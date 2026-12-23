"""Everything agentgateway talks to, as far as its config can tell: Authelia's
discovery document, Gemini, OpenRouter, llama-cpp and Trilium's MCP server.

Run by agentgateway-contract.py in a container that answers to all their names,
on a network with no way out. The paths tell them apart. A prompt decides who
fails: `fail:<model>` in it makes that model answer 429, like a spent quota.

Every request goes to stdout as one JSON line, for the contract to read back.
"""

import json
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# What Gemini 3 signs a tool call with, and wants back on the next request.
SIGNATURE = "Cv8BAb4+9vcontract/test+signature=="
USAGE = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}


def discovery(host):
    issuer = f"https://{host}"
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/api/oidc/authorization",
        "token_endpoint": f"{issuer}/api/oidc/token",
        "jwks_uri": f"{issuer}/jwks.json",
        "response_types_supported": ["code"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
    }


def completion(model):
    message = {"role": "assistant", "content": f"answered by {model}"}
    return {
        "id": "chatcmpl-contract",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": USAGE,
    }


def gemini(model, body):
    """(status, answer): a signed tool call when tools are offered, then text
    once the result comes back with the signature it was signed with."""
    parts = [part for content in body.get("contents", []) for part in content.get("parts", [])]
    calls = [part for part in parts if "functionCall" in part]
    if any(part.get("thoughtSignature") != SIGNATURE for part in calls):
        message = "Function call is missing a thought_signature in functionCall parts"
        return 400, {"error": {"code": 400, "message": message, "status": "INVALID_ARGUMENT"}}
    answer = {"text": f"answered by {model}"}
    if body.get("tools") and not calls:
        name = body["tools"][0]["functionDeclarations"][0]["name"]
        answer = {"functionCall": {"name": name, "args": {}}, "thoughtSignature": SIGNATURE}
    return 200, {
        "candidates": [{"index": 0, "content": {"role": "model", "parts": [answer]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        "modelVersion": model,
    }


def mcp(body):
    results = {
        "initialize": {
            "protocolVersion": body.get("params", {}).get("protocolVersion"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "trilium", "version": "0"},
        },
        "tools/list": {"tools": [{"name": "search_notes", "inputSchema": {"type": "object"}}]},
    }
    return {"jsonrpc": "2.0", "id": body["id"], "result": results.get(body["method"], {})}


class Upstreams(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def reply(self, status, body=None, content_type="application/json"):
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_request(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw) if raw else {}
        path, _, query = self.path.partition("?")
        headers = {name.lower(): value for name, value in self.headers.items()}
        print(json.dumps({"path": path, "query": query, "headers": headers, "body": body}), flush=True)

        if path == "/.well-known/openid-configuration":
            return self.reply(200, discovery(self.headers["Host"]))
        if path == "/jwks.json":
            return self.reply(200, {"keys": []})
        if path == "/mcp":
            return self.reply(200, mcp(body)) if "id" in body else self.reply(202)
        if path == "/api/v1/models":
            return self.reply(200, {"object": "list", "data": [{"id": "contract/live-catalogue", "object": "model"}]})
        if path.startswith("/v1beta/models/"):
            return self.answer_gemini(path.rsplit("/", 1)[1].partition(":")[0], body, "stream" in path)
        if path.endswith("/chat/completions"):
            if f"fail:{body['model']}" in json.dumps(body):
                return self.reply(429, {"error": {"message": "quota"}})
            return self.reply(200, completion(body["model"]))
        return self.reply(404, {"error": f"nothing at {path}"})

    def answer_gemini(self, model, body, streamed):
        if f"fail:{model}" in json.dumps(body):
            return self.reply(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
        status, answer = gemini(model, body)
        if streamed and status == 200:
            return self.reply(200, f"data: {json.dumps(answer)}\r\n\r\n".encode(), "text/event-stream")
        return self.reply(status, answer)

    do_GET = do_POST = do_DELETE = handle_request


def serve(port, context=None):
    server = ThreadingHTTPServer(("0.0.0.0", port), Upstreams)
    if context:
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever).start()


if __name__ == "__main__":
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(sys.argv[1], sys.argv[2])
    serve(443, tls)
    serve(8080)
