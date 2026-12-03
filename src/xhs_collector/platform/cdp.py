import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import time
from collections import deque
from urllib.parse import urlsplit

from ..contract import Code, CollectorError

_MAX_MESSAGE = 16 * 1024 * 1024
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class CDPError(Exception):
    pass


def _loopback_url(url, port):
    parts = urlsplit(url)
    if (parts.scheme != "ws" or parts.netloc != f"127.0.0.1:{port}"
            or parts.query or parts.fragment
            or not parts.path.startswith("/devtools/page/")
            or len(parts.path.split("/")) != 4
            or not parts.path.split("/")[-1].isalnum()):
        raise CDPError("invalid loopback websocket endpoint")
    return parts.path


def _event_metadata(reply):
    method = reply.get("method")
    if not isinstance(method, str):
        return None
    if not method.startswith("Network."):
        return reply
    params = reply.get("params", {})
    metadata = {"requestId": params.get("requestId")}
    if method == "Network.responseReceived":
        response = params["response"]
        url = urlsplit(response["url"])
        metadata["type"] = params.get("type", "")
        metadata["response"] = {
            "url": url._replace(query="", fragment="").geturl(), "status": response["status"],
            "mimeType": response.get("mimeType", ""),
        }
    elif method not in ("Network.loadingFinished", "Network.loadingFailed"):
        return None
    return {"method": method, "params": metadata}


class _WebSocket:
    def __init__(self, url, port, timeout):
        path = _loopback_url(url, port)
        nonce = base64.b64encode(os.urandom(16)).decode("ascii")
        self.socket = socket.create_connection(("127.0.0.1", port), timeout)
        self.buffer = bytearray()
        self.fragments = bytearray()
        self.fragmented = False
        self.pending_frame = None
        try:
            self.socket.sendall((
                f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii"))
            deadline = time.monotonic() + timeout
            while b"\r\n\r\n" not in self.buffer:
                self._receive(deadline)
                if len(self.buffer) > 65536:
                    raise CDPError("websocket handshake too large")
            end = self.buffer.index(b"\r\n\r\n")
            header = bytes(self.buffer[:end])
            del self.buffer[:end + 4]
            status, *lines = header.decode("ascii").split("\r\n")
            headers = dict((key.lower(), value.strip()) for key, value in
                           (line.split(":", 1) for line in lines))
            expected = base64.b64encode(hashlib.sha1((nonce + _GUID).encode("ascii")).digest()).decode("ascii")
            if status.split(" ")[1] != "101" or headers.get("sec-websocket-accept") != expected:
                raise CDPError("websocket handshake rejected")
        except BaseException:
            self.close()
            raise

    def _receive(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout()
        self.socket.settimeout(remaining)
        chunk = self.socket.recv(65536)
        if not chunk:
            raise ConnectionError("websocket closed")
        self.buffer.extend(chunk)

    def _read(self, size, deadline):
        while len(self.buffer) < size:
            self._receive(deadline)
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def send(self, opcode, payload=b""):
        length = len(payload)
        mask = os.urandom(4)
        if length < 126:
            header = bytes((0x80 | opcode, 0x80 | length))
        elif length <= 65535:
            header = bytes((0x80 | opcode, 0xfe)) + struct.pack("!H", length)
        else:
            header = bytes((0x80 | opcode, 0xff)) + struct.pack("!Q", length)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self.socket.settimeout(5)
        self.socket.sendall(header + mask + masked)

    def receive(self, deadline):
        while True:
            if self.pending_frame is None:
                while len(self.buffer) < 2:
                    self._receive(deadline)
                first, second = self.buffer[:2]
                opcode, final = first & 0x0f, bool(first & 0x80)
                length = second & 0x7f
                extra = {126: 2, 127: 8}.get(length, 0)
                header = self._read(2 + extra, deadline)
                if extra:
                    length = int.from_bytes(header[2:], "big")
                if first & 0x70 or second & 0x80 or length > _MAX_MESSAGE or (
                    opcode >= 8 and (not final or length > 125)
                ):
                    raise CDPError("invalid websocket frame")
                self.pending_frame = opcode, final, length
            opcode, final, length = self.pending_frame
            payload = self._read(length, deadline)
            self.pending_frame = None
            if opcode == 8:
                raise ConnectionError("websocket closed")
            if opcode == 9:
                self.send(10, payload)
                continue
            if opcode == 10:
                continue
            if (opcode == 0 and not self.fragmented) or (opcode == 1 and self.fragmented) or opcode not in (0, 1):
                raise CDPError("invalid websocket message")
            self.fragments.extend(payload)
            if len(self.fragments) > _MAX_MESSAGE:
                raise CDPError("websocket message too large")
            self.fragmented = not final
            if final:
                result = json.loads(self.fragments)
                self.fragments.clear()
                if not isinstance(result, dict):
                    raise CDPError("invalid CDP message")
                return result

    def close(self):
        self.socket.close()


class CDPClient:
    def __init__(self, port, timeout=5, *, transport=_WebSocket):
        if type(port) is not int or not 0 < port < 65536:
            raise CDPError("invalid CDP port")
        self.port = port
        self.timeout = timeout
        self.transport = transport
        self.socket = None
        self.page_id = None
        self.sequence = 0
        self.generation = 0
        self.events = deque(maxlen=2000)
        self.last_ping = 0

    def connect(self):
        self.close()
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CDPError("dedicated browser page unavailable")
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=remaining)
                try:
                    connection.request("GET", "/json/list")
                    response = connection.getresponse()
                    if response.status != 200:
                        raise CDPError("CDP page listing failed")
                    pages = [entry for entry in json.loads(response.read(_MAX_MESSAGE))
                             if entry["type"] == "page"]
                finally:
                    connection.close()
                if pages:
                    break
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.15, remaining))
            page = next((entry for entry in pages if entry["id"] == self.page_id), None)
            if page is None:
                page = next((entry for entry in pages if entry.get("url") == "about:blank"), pages[0])
            url = page["webSocketDebuggerUrl"]
            _loopback_url(url, self.port)
            self.socket = self.transport(url, self.port, self.timeout)
            self.page_id = page["id"]
            self.generation += 1
            self.last_ping = time.monotonic()
        except (OSError, ValueError, TypeError, KeyError, IndexError, http.client.HTTPException) as error:
            raise CDPError("CDP connection failed") from error

    def _send(self, method, params):
        self.sequence += 1
        message = {"id": self.sequence, "method": method, "params": params}
        self.socket.send(1, json.dumps(message).encode("utf-8"))
        deadline = time.monotonic() + self.timeout
        while True:
            reply = self.socket.receive(deadline)
            if reply.get("id") == self.sequence:
                if "error" in reply:
                    raise CDPError("CDP command failed")
                return reply.get("result", {})
            event = _event_metadata(reply)
            if event is not None:
                self.events.append(event)

    def command(self, method, params=None, *, retry=False):
        for attempt in range(2 if retry else 1):
            try:
                if self.socket is None:
                    self.connect()
                return self._send(method, {} if params is None else params)
            except (OSError, ValueError):
                self.close()
                if not retry or attempt:
                    raise CDPError("CDP connection interrupted") from None

    def event(self, deadline):
        if self.events:
            return self.events.popleft()
        if self.socket is None:
            raise CDPError("CDP session closed")
        while time.monotonic() < deadline:
            if time.monotonic() - self.last_ping >= 10:
                self.socket.send(9, b"keepalive")
                self.last_ping = time.monotonic()
            try:
                reply = self.socket.receive(min(deadline, time.monotonic() + 5))
            except socket.timeout:
                continue
            except (OSError, ValueError):
                self.close()
                raise CDPError("CDP event stream interrupted") from None
            event = _event_metadata(reply)
            if event is not None:
                return event
        return None

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None
        self.events.clear()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.close()


def validate_uid(expected, observed):
    if not isinstance(expected, str) or not expected or expected != observed:
        raise CollectorError(Code.SAFETY_GUARD_TRIPPED, "ACCOUNT_MISMATCH")
