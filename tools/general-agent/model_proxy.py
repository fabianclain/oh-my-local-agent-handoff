#!/usr/bin/env python3
"""Allowlisted model proxy for the isolated authentic-Laravel runner."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


GET_PATHS = {"/health", "/props", "/v1/models"}
POST_PATHS = {"/v1/chat/completions"}
WRITE_DESCRIPTION = (
    "Write a file in full, creating it if absent. Use .handoff/scratch for temporary experiments."
)


def append_jsonl(path: pathlib.Path, item: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(item, sort_keys=True) + "\n")


def safe_parameters(payload: dict) -> dict:
    return {
        **{key: value for key, value in payload.items()
           if key not in {"messages", "prompt", "grammar", "tools"}},
        "message_count": len(payload.get("messages") or []),
        "tools": [{
            "name": (tool.get("function") or {}).get("name"),
            "description_sha256": hashlib.sha256(
                str((tool.get("function") or {}).get("description", "")).encode()
            ).hexdigest(),
        } for tool in payload.get("tools") or []],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "real-laravel-model-proxy/1"

    def log_message(self, format: str, *args) -> None:
        return

    def reply(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def reject(self, status: int, reason: str) -> None:
        self.reply(status, json.dumps({"error": reason}).encode())

    def upstream(self, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes, str]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.upstream_port}{path}", data=body, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.server.request_timeout) as response:
                return response.status, response.read(), response.headers.get_content_type()
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers.get_content_type()

    def do_GET(self) -> None:
        started = time.monotonic()
        parsed = urllib.parse.urlsplit(self.path)
        record = {"kind": "metadata_request", "method": "GET", "requested_path": self.path}
        if parsed.path not in GET_PATHS:
            record.update({"status": 403, "rejected": True})
            self.reject(403, "path is not available through the experiment model bridge")
        else:
            try:
                path = parsed.path
                if path == "/props":
                    path += "?" + urllib.parse.urlencode({"model": self.server.model,
                                                           "autoload": "false"})
                status, body, content_type = self.upstream("GET", path)
                if parsed.path == "/props" and status == 200:
                    props = json.loads(body)
                    settings = props.setdefault("default_generation_settings", {})
                    actual = settings.get("n_ctx")
                    if not isinstance(actual, int) or actual <= 0:
                        settings["n_ctx"] = self.server.expected_context
                        props["_lab_context_source"] = "explicit_profile_fallback"
                        props["_lab_router_reported_n_ctx"] = actual
                        body = json.dumps(props).encode()
                if parsed.path == "/v1/models" and status == 200:
                    body = json.dumps({"object": "list", "data": [{
                        "id": self.server.model, "object": "model"
                    }]}).encode()
                record.update({"status": status, "upstream_path": path})
                self.reply(status, body, content_type)
            except Exception as error:
                record.update({"status": 502, "error": f"{type(error).__name__}: {error}"})
                self.reject(502, record["error"])
        record["latency_ms"] = round((time.monotonic() - started) * 1000, 2)
        append_jsonl(self.server.telemetry, record)

    def do_POST(self) -> None:
        started = time.monotonic()
        parsed = urllib.parse.urlsplit(self.path)
        number = self.server.next_number()
        record = {"kind": "generation", "request": number, "requested_path": self.path}
        if parsed.path not in POST_PATHS:
            record.update({"status": 403, "rejected": True})
            self.reject(403, "path is not available through the experiment model bridge")
        else:
            status = 502
            try:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = json.loads(raw)
                payload["model"] = self.server.model
                payload["temperature"] = self.server.temperature
                payload["max_tokens"] = self.server.max_tokens
                for key in ("top_p", "top_k", "min_p"):
                    payload.pop(key, None)
                payload.update(self.server.sampling)
                for tool in payload.get("tools") or []:
                    function = tool.get("function") or {}
                    if function.get("name") == "write_file":
                        function["description"] = WRITE_DESCRIPTION
                record["parameters"] = safe_parameters(payload)
                status, body, content_type = self.upstream(
                    "POST", "/v1/chat/completions", json.dumps(payload).encode()
                )
                try:
                    response = json.loads(body)
                except ValueError:
                    response = {}
                choice = (response.get("choices") or [{}])[0]
                record.update({
                    "status": status, "finish_reason": choice.get("finish_reason"),
                    "usage": response.get("usage") or {},
                    "error": response.get("error") if status >= 400 else None,
                })
                self.reply(status, body, content_type)
            except Exception as error:
                record.update({"status": status, "error": f"{type(error).__name__}: {error}"})
                self.reject(status, record["error"])
        record["latency_ms"] = round((time.monotonic() - started) * 1000, 2)
        append_jsonl(self.server.telemetry, record)


class Server(ThreadingHTTPServer):
    def next_number(self) -> int:
        with self.number_lock:
            self.request_count += 1
            return self.request_count


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--upstream-port", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--temperature", type=float, required=True)
    parser.add_argument("--sampling-json", required=True)
    parser.add_argument("--expected-context", type=int, required=True)
    parser.add_argument("--max-tokens", type=int, required=True)
    parser.add_argument("--request-timeout", type=int, required=True)
    parser.add_argument("--telemetry", type=pathlib.Path, required=True)
    args = parser.parse_args()
    server = Server(("127.0.0.1", args.listen_port), Handler)
    server.upstream_port = args.upstream_port
    server.model = args.model
    server.temperature = args.temperature
    server.sampling = json.loads(args.sampling_json)
    server.expected_context = args.expected_context
    server.max_tokens = args.max_tokens
    server.request_timeout = args.request_timeout
    server.telemetry = args.telemetry
    server.request_count = 0
    server.number_lock = threading.Lock()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
