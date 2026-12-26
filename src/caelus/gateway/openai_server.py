"""Zero-dependency OpenAI-compatible local HTTP gateway (`caelus serve`)."""

from __future__ import annotations

import hmac
import json
import logging
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

from caelus import __version__
from caelus.ipc.client import NamedPipeClient, PipeConnectionError
from caelus.protocols import CaelusError

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1_048_576
MAX_STREAM_CHUNKS = 4_000
MAX_RESPONSE_CHARS = 128_000

MODEL_TO_COMPANION: Dict[str, str] = {
    "caelus-local": "satura",
    "caelus-satura": "satura",
    "caelus-thena": "thena",
    "caelus-luna": "luna",
    "caelus-orbita": "orbita",
}

_MODEL_IDS: Tuple[str, ...] = tuple(MODEL_TO_COMPANION.keys())


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                txt = str(item.get("text") or "").strip()
                if txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _build_prompt_from_messages(messages: Any) -> Tuple[Optional[str], Optional[str]]:
    """Validates OpenAI messages list and renders a bounded turn prompt."""
    if not isinstance(messages, list) or not messages:
        return None, "'messages' must be a non-empty list."
    rendered: List[str] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            return None, f"messages[{idx}] must be an object."
        role = str(msg.get("role") or "user").strip().lower()
        text = _extract_message_text(msg.get("content"))
        if not text:
            continue
        rendered.append((role, text))  # type: ignore[arg-type]
    if not rendered:
        return None, "'messages' must contain at least one non-empty text message."
    if len(rendered) == 1 and rendered[0][0] == "user":  # type: ignore[index]
        return rendered[0][1], None  # type: ignore[index]
    return "\n\n".join(f"{r.upper()}: {t}" for r, t in rendered), None


def _close_quietly(client: Any) -> None:
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _make_handler_class(
    client_factory: Callable[[], Any],
    api_key: Optional[str],
) -> type[BaseHTTPRequestHandler]:
    expected_key = api_key if (api_key and api_key.strip()) else None

    class _CaelusOpenAIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.debug("caelus serve: " + format, *args)

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(self, status: int, message: str, err_type: str) -> None:
            self._send_json(
                status,
                {"error": {"message": message, "type": err_type}},
            )

        def _is_authorized(self) -> bool:
            if expected_key is None:
                return True
            auth = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not auth.startswith(prefix):
                return False
            token = auth[len(prefix) :].strip()
            return hmac.compare_digest(token, expected_key)

        def _check_daemon_online(self) -> bool:
            client = client_factory()
            try:
                res = client.health_check()
                return isinstance(res, dict) and str(res.get("status", "")).lower() in ("ok", "running")
            except Exception:
                return False
            finally:
                _close_quietly(client)

        def _drain_request_body(self, max_bytes: int = 65536) -> None:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return
            try:
                remaining = min(max(0, int(raw_len)), max(0, int(max_bytes)))
            except ValueError:
                return
            while remaining > 0:
                try:
                    chunk = self.rfile.read(min(remaining, 8192))
                except OSError:
                    return
                if not chunk:
                    return
                remaining -= len(chunk)

        def _read_json_body(self) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str, str]]]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return None, (400, "Missing Content-Length header.", "invalid_request_error")
            try:
                length = int(raw_len)
            except ValueError:
                return None, (400, "Invalid Content-Length header.", "invalid_request_error")
            if length < 0:
                return None, (400, "Invalid Content-Length header.", "invalid_request_error")
            if length > MAX_BODY_BYTES:
                self._drain_request_body()
                return None, (413, f"Request body exceeds limit ({MAX_BODY_BYTES} bytes).", "invalid_request_error")
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return None, (400, f"Invalid JSON body: {exc}", "invalid_request_error")
            if not isinstance(parsed, dict):
                return None, (400, "Request body must be a JSON object.", "invalid_request_error")
            return parsed, None

        def _write_sse(self, payload: Dict[str, Any]) -> None:
            data = f"data: {json.dumps(payload)}\n\n".encode("utf-8")
            self.wfile.write(data)
            self.wfile.flush()

        def _handle_streaming(
            self,
            client: Any,
            stream_iter: Iterator[str],
            first_chunk: Optional[str],
            completion_id: str,
            created: int,
            model_name: str,
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            total_chars = 0
            chunks_sent = 0
            try:
                def _emit_delta(text: str) -> bool:
                    nonlocal total_chars, chunks_sent
                    if not text:
                        return True
                    remaining = MAX_RESPONSE_CHARS - total_chars
                    if remaining <= 0 or chunks_sent >= MAX_STREAM_CHUNKS:
                        return False
                    piece = text[:remaining]
                    total_chars += len(piece)
                    chunks_sent += 1
                    self._write_sse(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model_name,
                            "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                        }
                    )
                    return True

                if first_chunk is not None:
                    if not _emit_delta(str(first_chunk)):
                        first_chunk = None
                if total_chars < MAX_RESPONSE_CHARS and chunks_sent < MAX_STREAM_CHUNKS:
                    for delta in stream_iter:
                        if not _emit_delta(str(delta)):
                            break

                self._write_sse(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    }
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            finally:
                _close_quietly(client)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "version": __version__,
                        "daemon_online": self._check_daemon_online(),
                    },
                )
                return

            if path == "/v1/models":
                if not self._is_authorized():
                    self._send_error_json(401, "Missing or invalid Bearer token.", "authentication_error")
                    return
                created = int(time.time())
                self._send_json(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {"id": mid, "object": "model", "created": created, "owned_by": "caelus"}
                            for mid in _MODEL_IDS
                        ],
                    },
                )
                return

            self._send_error_json(404, f"Unknown endpoint: {path}", "not_found_error")

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path != "/v1/chat/completions":
                self._drain_request_body()
                self._send_error_json(404, f"Unknown endpoint: {path}", "not_found_error")
                return

            if not self._is_authorized():
                self._drain_request_body()
                self._send_error_json(401, "Missing or invalid Bearer token.", "authentication_error")
                return

            body, err = self._read_json_body()
            if err is not None:
                self._send_error_json(*err)
                return
            assert body is not None

            prompt, msg_err = _build_prompt_from_messages(body.get("messages"))
            if msg_err is not None or prompt is None:
                self._send_error_json(400, msg_err or "Invalid messages.", "invalid_request_error")
                return

            model_name = str(body.get("model") or "caelus-local").strip()
            companion_id = MODEL_TO_COMPANION.get(model_name, "satura")
            stream = bool(body.get("stream", False))
            session_id = str(body.get("user") or f"openai-{uuid.uuid4().hex[:8]}").strip()
            completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
            created = int(time.time())

            client = client_factory()
            try:
                stream_iter = iter(
                    client.stream_turn(
                        prompt=prompt,
                        session_id=session_id,
                        companion_id=companion_id,
                    )
                )
                first_chunk = next(stream_iter, None)
            except (PipeConnectionError, CaelusError, ConnectionError, OSError) as exc:
                _close_quietly(client)
                self._send_error_json(503, f"CAELUS daemon unavailable: {exc}", "service_unavailable")
                return
            except Exception as exc:
                _close_quietly(client)
                self._send_error_json(500, f"Internal error: {exc}", "internal_error")
                return

            if stream:
                self._handle_streaming(client, stream_iter, first_chunk, completion_id, created, model_name)
                return

            parts: List[str] = []
            total_chars = 0
            chunks_seen = 0
            try:
                if first_chunk is not None:
                    txt = str(first_chunk)[:MAX_RESPONSE_CHARS]
                    parts.append(txt)
                    total_chars += len(txt)
                    chunks_seen += 1
                for delta in stream_iter:
                    if chunks_seen >= MAX_STREAM_CHUNKS or total_chars >= MAX_RESPONSE_CHARS:
                        break
                    txt = str(delta)[: MAX_RESPONSE_CHARS - total_chars]
                    parts.append(txt)
                    total_chars += len(txt)
                    chunks_seen += 1
            except (PipeConnectionError, CaelusError, ConnectionError, OSError) as exc:
                self._send_error_json(503, f"CAELUS daemon unavailable: {exc}", "service_unavailable")
                return
            finally:
                _close_quietly(client)

            self._send_json(
                200,
                {
                    "id": completion_id,
                    "object": "chat.completion",
                    "created": created,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "".join(parts)},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

    return _CaelusOpenAIHandler


class CaelusOpenAIServer:
    """Loopback OpenAI-compatible HTTP server backed by CAELUS NamedPipeClient."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8000,
        client_factory: Optional[Callable[[], Any]] = None,
        api_key: Optional[str] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.api_key = api_key
        factory = client_factory or NamedPipeClient
        handler_cls = _make_handler_class(factory, api_key=api_key)
        self._httpd = ThreadingHTTPServer((self.host, self.port), handler_cls)
        self._httpd.daemon_threads = True
        self._httpd.allow_reuse_address = True

    @property
    def server_address(self) -> Tuple[str, int]:
        addr = self._httpd.server_address
        return (str(addr[0]), int(addr[1]))

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        self._httpd.serve_forever(poll_interval=poll_interval)

    def shutdown(self) -> None:
        self._httpd.shutdown()

    def server_close(self) -> None:
        self._httpd.server_close()

    def __enter__(self) -> "CaelusOpenAIServer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.server_close()
