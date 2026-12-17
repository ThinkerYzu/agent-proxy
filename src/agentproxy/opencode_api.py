"""HTTP and server-sent events for the private OpenCode process."""

from __future__ import annotations

import base64
import http.client
import json
import select
import socket
from threading import Thread
import time
from urllib.parse import quote, urlsplit

from agentproxy import log


def session_path(session_id: str) -> str:
    return "/api/session/" + quote(session_id, safe="")


class OpenCodeError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class OpenCodeAPI:
    def __init__(self, url: str, password: str):
        address = urlsplit(url)
        if (address.scheme != "http" or address.hostname != "127.0.0.1"
                or not address.port or address.netloc != f"127.0.0.1:{address.port}"
                or address.path or address.query or address.fragment):
            raise OpenCodeError("OpenCode returned an invalid private server address")
        self.port = address.port
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}"}

    def connection(self, timeout: float):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)

    def request(self, method, path, body=None):
        connection = self.connection(15)
        try:
            headers = {**self.headers, "Content-Type": "application/json"} if body is not None else self.headers
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            raw = response.read()
            try:
                payload = json.loads(raw) if raw else {}
            except ValueError as exc:
                raise OpenCodeError(f"OpenCode HTTP {response.status} did not return JSON", response.status) from exc
            if not 200 <= response.status < 300:
                detail = payload.get("message", response.reason) if isinstance(payload, dict) else response.reason
                raise OpenCodeError(f"OpenCode HTTP {response.status}: {detail}", response.status)
            if not isinstance(payload, dict):
                raise OpenCodeError("OpenCode returned an unexpected HTTP response")
            return payload
        except (OSError, http.client.HTTPException) as exc:
            raise OpenCodeError(f"OpenCode request failed: {exc}") from exc
        finally:
            connection.close()


class OpenCodeEvents:
    """Read SSE on a dedicated thread, with ordered JSON lines for the main loop."""

    def __init__(self, api: OpenCodeAPI):
        self._reader, writer = socket.socketpair()
        self._buffer = b""
        self._thread = Thread(target=self._pump, args=(api, writer), daemon=True)
        self._thread.start()

    def fileno(self):
        return self._reader.fileno()

    def close(self):
        self._reader.close()

    def wait_connected(self, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                break
            data = self._reader.recv(65536)
            if not data:
                break
            events = self.feed(data)
            if events and events[0].get("type") == "server.connected":
                return events[1:]
            if events:
                break
        raise OpenCodeError("OpenCode event stream did not send its handshake")

    def feed(self, data: bytes):
        *lines, self._buffer = (self._buffer + data).split(b"\n")
        return [json.loads(line) for line in lines]

    @staticmethod
    def _pump(api, writer):
        # The server sends heartbeat events while no session is running.
        connection = api.connection(90)
        try:
            with writer:
                connection.request("GET", "/api/event", headers={**api.headers, "Accept": "text/event-stream"})
                with connection.getresponse() as response:
                    if response.status != 200 or response.headers.get_content_type() != "text/event-stream":
                        raise OpenCodeError(f"OpenCode refused event subscription (HTTP {response.status})")
                    frame = []
                    for line in response:
                        line = line.rstrip(b"\r\n")
                        if line.startswith(b"data:"):
                            frame.append(line.removeprefix(b"data:").removeprefix(b" "))
                        elif not line and frame:
                            event = json.loads(b"\n".join(frame))
                            writer.sendall(json.dumps(event).encode() + b"\n")
                            frame.clear()
        except (OSError, http.client.HTTPException, ValueError, OpenCodeError) as failure:
            log.log_text("opencode", f"event stream closed: {failure}")
        finally:
            connection.close()
