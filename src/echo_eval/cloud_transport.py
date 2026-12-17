"""Agent RPC and streamed file transfer on one persistent WebSocket."""
from __future__ import annotations

from io import BytesIO
import ipaddress
import json
import os
import re
import ssl
import threading
import time
import uuid
from typing import Any, BinaryIO, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit

from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.sync.client import ClientConnection, connect as ws_connect


CHUNK_BYTES = 256 * 1024
MAX_MESSAGE_BYTES = 32 * 1024 * 1024
CA_FILE_ENV = "ECHO_EVAL_CA_FILE"


def normalize_host(value: str) -> str:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        hostname = value.rstrip(".").encode("idna").decode("ascii").lower()
        labels = hostname.split(".")
        if len(hostname) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            raise ValueError("地址格式无效") from None
        return hostname


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def agent_origin(value: str) -> str:
    """Use WSS on port 8780 for bare hosts, except for local loopback."""
    address = value.strip()
    explicit_scheme = "://" in address
    try:
        if not address or any(char.isspace() for char in address):
            raise ValueError
        if not explicit_scheme:
            if address.count(":") > 1 and not address.startswith("["):
                address = f"[{ipaddress.IPv6Address(address)}]"
            address = f"wss://{address}"
        url = urlsplit(address)
        scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(url.scheme)
        port = url.port
        if (not scheme or not url.hostname or port == 0 or url.username is not None or
                url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError
        host = normalize_host(url.hostname)
        if not explicit_scheme:
            port = port or 8780
            if _is_loopback(host):
                scheme = "ws"
        netloc = f"[{host}]" if ":" in host else host
        if port is not None:
            netloc += f":{port}"
        return urlunsplit((scheme, netloc, "", "", ""))
    except ValueError:
        raise ValueError("云端地址无效，请填写 IP、主机名或 WebSocket 地址（例如 wss://服务器IP:8780）。") from None


class AgentTLSError(URLError):
    """Safe local diagnostic for both control and live connections."""


def connect(endpoint: str, **options: Any) -> ClientConnection:
    context = None
    if endpoint.startswith("wss://"):
        context = ssl.create_default_context()
        ca_file = os.environ.get(CA_FILE_ENV, "").strip()
        if ca_file:
            try:
                context.load_verify_locations(cafile=ca_file)
            except (OSError, ValueError) as error:
                raise AgentTLSError(f"无法加载根证书，请检查 {CA_FILE_ENV} 或现场端选择的 PEM 文件。") from error
    try:
        return ws_connect(endpoint, ssl=context, proxy=None, compression=None, **options)
    except ssl.SSLCertVerificationError as error:
        raise AgentTLSError("云端证书校验失败，请核对根证书、有效期和证书中的 IP 或域名。") from error
    except ssl.SSLError as error:
        raise AgentTLSError("云端 TLS 握手失败，请检查该地址和端口是否已启用 HTTPS。") from error


class CloudResponseError(HTTPError):
    def __init__(self, path: str, status: int, body: Any):
        # Python 3.9 skips HTTPError.url and close() initialization for fp=None.
        super().__init__(path, status, "云端请求失败", hdrs=None, fp=BytesIO())
        self.body = body


class _ReplyTimeout(TimeoutError):
    pass


class _Reply:
    def __init__(self, target: BinaryIO | None):
        self.condition = threading.Condition()
        self.target = target
        self.response: tuple[int, Any] | None = None
        self.binary = False
        self.finished = False
        self.last_activity = time.monotonic()
        self.error: Exception | None = None

    def accept(self, message: dict | bytes) -> bool:
        with self.condition:
            if self.finished:
                return False
            confirmed = False
            try:
                if isinstance(message, bytes):
                    if not self.binary or self.target is None or not 0 < len(message) <= CHUNK_BYTES:
                        raise URLError("无效的 WebSocket 文件数据")
                    self.target.write(message)
                elif message["type"] == "response":
                    status = message.get("status")
                    if self.response is not None or not isinstance(status, int) or not 200 <= status <= 599:
                        raise URLError("无效的 WebSocket 响应")
                    self.response = status, message.get("body")
                    self.binary = message.get("binary") is True
                    if self.binary != (200 <= status < 300 and self.target is not None):
                        raise URLError("WebSocket 响应的文件类型不匹配")
                    self.finished = not self.binary
                    confirmed = 200 <= status < 300
                elif message["type"] == "end" and self.binary:
                    self.finished = True
                else:
                    raise URLError("无效的 WebSocket 消息顺序")
            except OSError as error:
                self.error = error
                self.finished = True
            self.last_activity = time.monotonic()
            self.condition.notify_all()
            return confirmed

    def fail(self, error: Exception) -> None:
        with self.condition:
            if not self.finished:
                self.error = error
                self.finished = True
                self.condition.notify_all()

    def done(self) -> bool:
        with self.condition:
            return self.finished

    def wait(self, timeout: float) -> tuple[int, Any]:
        with self.condition:
            while not self.finished:
                remaining = self.last_activity + timeout - time.monotonic()
                if remaining <= 0:
                    self.error = _ReplyTimeout("等待云端 WebSocket 响应超时")
                    self.finished = True
                    break
                self.condition.wait(remaining)
            if self.error:
                raise self.error
            assert self.response is not None
            return self.response


class WebSocketRpc:
    def __init__(
        self, origin: str, headers: dict[str, str], *, on_connection: Callable[[bool], None] | None = None,
        on_disconnect: Callable[[str], None] | None = None,
    ):
        self.endpoint = agent_origin(origin) + "/ws/agent"
        self.headers = headers
        self._on_connection = on_connection
        self._on_disconnect = on_disconnect
        self._condition = threading.Condition()
        self._socket: ClientConnection | None = None
        self._disconnecting = False
        self._confirmed = False
        self._pending: dict[str, tuple[ClientConnection, _Reply]] = {}
        self._revision = 0
        self._state: dict[str, Any] = {}

    def _connect(self) -> ClientConnection:
        # The caller holds the lock until its request is registered. A close received
        # immediately after the upgrade can then report the real error to that request.
        self._condition.wait_for(lambda: not self._disconnecting)
        if self._socket is None:
            try:
                self._socket = connect(self.endpoint, additional_headers=self.headers, max_size=MAX_MESSAGE_BYTES,
                                       ping_interval=15, ping_timeout=15, close_timeout=2)
            except AgentTLSError:
                raise
            except InvalidStatus as error:
                raise CloudResponseError(self.endpoint, error.response.status_code, None) from error
            except (WebSocketException, OSError) as error:
                raise URLError(f"连接云端 WebSocket 失败 ({type(error).__name__})") from error
            receive_thread = threading.Thread(target=self._receive, args=(self._socket,), daemon=True,
                                              name="cloud-websocket")
            receive_thread.start()
        return self._socket

    def _confirm_connection(self, socket: ClientConnection) -> None:
        # An HTTP upgrade opens the socket. The cloud registers the Agent afterward.
        with self._condition:
            if self._socket is socket and not self._confirmed:
                self._confirmed = True
                if self._on_connection is not None:
                    self._on_connection(True)

    def _disconnect(
        self, socket: ClientConnection, error: Exception, detail: str, *, closing: bool = False,
    ) -> None:
        with self._condition:
            if self._socket is not socket:
                return
            self._socket = None
            self._disconnecting = True
            self._confirmed = False
            pending = [reply for owner, reply in self._pending.values() if owner is socket]
            self._state = {}
            self._revision += 1
            self._condition.notify_all()
        try:
            for reply in pending:
                reply.fail(error)
            if not closing:
                if self._on_connection is not None:
                    self._on_connection(False)
                if self._on_disconnect is not None:
                    self._on_disconnect(detail)
        finally:
            try:
                socket.close()
            finally:
                with self._condition:
                    self._disconnecting = False
                    self._condition.notify_all()

    def _connection_closed(self, socket: ClientConnection, error: ConnectionClosed | None = None) -> Exception:
        frame = (error.rcvd or error.sent) if error is not None else None
        code = frame.code if frame is not None else socket.close_code or 1006
        # Only log fixed reasons. Close frames may contain arbitrary server text.
        reason = frame.reason if frame is not None else socket.close_reason
        description = {
            "keepalive ping timeout": "保活响应超时",
            "Agent registration unavailable": "云端 Agent 注册暂不可用",
            "Invalid request": "请求校验失败",
            "Unexpected upload data": "上传数据校验失败",
        }.get(reason)
        detail = f"关闭码 {code}"
        if code == 4003:
            detail += "，云端拒绝 Agent 注册或撤销授权"
            failure = CloudResponseError(self.endpoint, 401, None)
        else:
            if description:
                detail += f"，{description}"
            failure = URLError(f"云端 WebSocket 已关闭（{detail}）")
        self._disconnect(socket, failure, detail)
        return failure

    def _receive(self, socket: ClientConnection) -> None:
        try:
            for frame in socket:
                if isinstance(frame, bytes):
                    if len(frame) <= 16:
                        raise ValueError("missing binary payload")
                    request_id, message = frame[:16].hex(), frame[16:]
                else:
                    message = json.loads(frame)
                    kind = message.get("type")
                    if kind == "state":
                        with self._condition:
                            if self._socket is socket and message != self._state:
                                self._state = message
                                self._revision += 1
                                self._confirm_connection(socket)
                                self._condition.notify_all()
                        continue
                    if kind not in ("response", "end") or not isinstance(message.get("id"), str):
                        raise ValueError("invalid response envelope")
                    request_id = message["id"]
                with self._condition:
                    pending = self._pending.get(request_id)
                if pending is not None and pending[0] is socket and pending[1].accept(message):
                    self._confirm_connection(socket)
        except ConnectionClosed as error:
            self._connection_closed(socket, error)
        except (WebSocketException, OSError, ValueError, AttributeError) as error:
            detail = f"接收失败（{type(error).__name__}）"
            self._disconnect(socket, URLError(f"云端 WebSocket 已断开（{detail}）"), detail)
        else:
            self._connection_closed(socket)

    def state(self) -> tuple[int, dict[str, Any]]:
        with self._condition:
            return self._revision, self._state.copy()

    def wait_state(self, since: int, timeout: float) -> None:
        with self._condition:
            self._condition.wait_for(lambda: self._revision != since, timeout)

    def request(self, method: str, path: str, *, body: Any = None,
                target: BinaryIO | None = None, source: BinaryIO | None = None,
                length: int = 0, sha256: str = "", timeout: float = 30) -> Any:
        request_id = uuid.uuid4()
        envelope = {"type": "request", "id": request_id.hex, "method": method, "path": path}
        if body is not None:
            envelope["body"] = body
        if target is not None:
            envelope["download"] = True
        if source is not None:
            envelope.update(length=length, sha256=sha256)
        with self._condition:
            socket = self._connect()
            reply = _Reply(target)
            self._pending[request_id.hex] = socket, reply
        try:
            socket.send(json.dumps(envelope, ensure_ascii=False))
            if source is not None:
                remaining = length
                while remaining and not reply.done():
                    chunk = source.read(min(CHUNK_BYTES, remaining))
                    if not chunk:
                        raise URLError("上传过程中证据文件已改变")
                    socket.send(request_id.bytes + chunk)
                    remaining -= len(chunk)
                # The response timeout measures time after the upload has been sent.
                with reply.condition:
                    reply.last_activity = time.monotonic()
            status, payload = reply.wait(timeout)
        except _ReplyTimeout:
            if source is not None or target is not None:
                self._disconnect(socket, URLError("云端 WebSocket 文件传输已中断"), "等待文件传输响应超时")
            raise
        except ConnectionClosed as error:
            raise self._connection_closed(socket, error) from error
        except (WebSocketException, OSError) as error:
            self._disconnect(socket, URLError("云端 WebSocket 请求已中断"), f"请求失败（{type(error).__name__}）")
            if isinstance(error, (URLError, TimeoutError)):
                raise
            raise URLError(f"云端 WebSocket 请求失败 ({type(error).__name__})") from error
        finally:
            with self._condition:
                self._pending.pop(request_id.hex, None)
        if not 200 <= status < 300:
            raise CloudResponseError(path, status, payload)
        return payload

    def close(self) -> None:
        with self._condition:
            socket = self._socket
        if socket is not None:
            self._disconnect(socket, URLError("现场 Agent 已关闭 WebSocket"), "现场 Agent 已关闭 WebSocket", closing=True)
