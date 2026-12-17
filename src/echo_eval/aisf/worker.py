"""One supervised process per S50 attempt. One sequential replay loop per slot."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import uuid

from . import protocol, transport

_output = threading.Lock()


def emit(lane, seq, kind, message):
    with _output:
        print(json.dumps(dict(lane=lane, seq=seq, kind=kind, message=message)), flush=True)


def classify(packet, session, trace):
    """Ignore unrelated frames and acknowledgments, count the first business result once."""
    if not isinstance(packet, dict) or not isinstance(packet.get("Header"), dict):
        return None
    head, data = packet["Header"], packet.get("Data")
    sid = head.get("ClientSessionId")
    echoed = head.get("traceparent") or head.get("TraceId") or head.get("traceId")
    if sid:
        if sid != session:
            return None
    elif not isinstance(echoed, str) or trace not in (echoed, *echoed.split("-")):
        return None
    data = data if isinstance(data, dict) else {}
    for part in (head, packet, data):
        if "RetCode" in part and str(part["RetCode"]) not in ("0", "200"):
            return False, "网关返回失败状态"
        if part.get("Success") is False:
            return False, "业务处理失败"
    status = str(data.get("TaskStatus", "")).lower()
    stream = str(data.get("StreamStatus", "")).lower()
    kind = data.get("MessageType") or head.get("MessageType")
    if kind in ("Error", "TaskError", "ErrorReport") or any(
            word in status or word in stream for word in ("fail", "cancel", "error", "timeout", "reject", "abort")):
        return False, "任务失败或取消"
    if kind == "UserOutput" and stream in ("", "completed"):
        return True, "收到 UserOutput"
    if kind == "TaskStatusReport" and status == "taskcompleted":
        return True, "收到 TaskCompleted"
    return None


def receive(client, websocket, session, trace, timeout):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        client.settimeout(remaining)
        try:
            opcode, body = client.recv_data()
        except websocket.WebSocketTimeoutException:
            break
        if opcode == websocket.ABNF.OPCODE_CLOSE:
            return False, "连接提前关闭"
        if opcode != websocket.ABNF.OPCODE_TEXT:
            continue
        try:
            result = classify(json.loads(body), session, trace)
        except (ValueError, UnicodeDecodeError):
            continue
        if result is not None:
            return result
    return False, "等待匹配的业务回包超时"


def request(job, jpeg, network, timeout, report):
    import websocket
    profile, identity, app, login, device, text, photo, package = job
    url, auth, ws, upload, context, pin = network
    session, trace = transport.new_protocol_id(), uuid.uuid4().hex
    token = protocol.get_token(profile, identity, app, login, auth, context, pin, timeout)
    report("连接网关")
    with socket.create_connection((ws.hostname, ws.port or 443), timeout=timeout) as tcp:
        with context.wrap_socket(tcp, server_hostname=ws.hostname) as tls:
            transport.verify_pin(tls, pin)
            client = websocket.WebSocket()
            try:
                client.connect(url, socket=tls, header={**identity, "Token": token, "AuthVersion": "1"},
                               suppress_origin=True, timeout=timeout, redirect_limit=0)
                report("上传截图")
                ref = protocol.upload_image(upload, context, pin, timeout, token, app, login, identity, jpeg)
                content = protocol.screenshot_content(photo, ref)
                frame = protocol.make_frame(identity, device, session, trace, text, package, content, token)
                client.send(transport.json_text(frame))
                report("已发送，等待业务回包")
                return receive(client, websocket, session, trace, timeout)
            finally:
                if client.connected:
                    client.shutdown()


def replay(lane, job, jpeg, network, config, stop):
    seq = 0
    stage = ""

    def report(message):
        nonlocal stage
        stage = message
        emit(lane, seq, "step", message)

    while not stop.is_set():
        seq += 1
        report("准备凭据")
        try:
            ok, message = request(job, jpeg, network, config["timeout"], report)
        except Exception as error:
            # No exception text, gateway bodies, identity headers or credentials leave this process.
            status = getattr(error, "status_code", None)
            reason = f"HTTP {status}" if isinstance(status, int) else type(error).__name__
            message = f"{stage}失败（{reason}）"
            ok = False
        emit(lane, seq, "ok" if ok else "fail", message)
        stop.wait(config["interval"])


def prepare(config):
    directory = Path(".runtime/aisf")
    if not 1 <= config["interval"] <= 60 or not 1 <= config["timeout"] <= 60:
        raise ValueError("Invalid request timing")
    override = os.getenv("AISF_TLS_DIR", "").strip()
    if override and not Path(override).is_absolute():
        raise transport.TLSConfigError("AISF_TLS_DIR 须为证书目录的绝对路径")
    tls = Path(override) if override else directory / "tls"
    random_accounts = transport.uses_pem(tls)
    if config.get("accountMode", "fixed") != ("random" if random_accounts else "fixed"):
        raise transport.TLSConfigError("并发证书模式已变化，请重新创建测试任务")
    gateway, auth, ws, upload, jobs = protocol.read_plan(
        directory, config["lanes"], random_accounts=random_accounts, run_key=config.get("runKey"))
    images = {}
    for job in jobs:
        profile, photo = job[0], job[6]
        if not random_accounts and not any(protocol.credential(profile, key) for key in ("password", "token")):
            raise ValueError("Missing AISF credential")
        if photo not in images:
            images[photo] = protocol.read_jpeg(photo)
            protocol.screenshot_content(photo, "check")
    pin = transport.read_pin(gateway.get("pin_sha256"))
    context = transport.tls_context(tls, pin)
    import websocket
    if not hasattr(websocket, "WebSocket"):
        raise ImportError("websocket-client")
    return jobs, images, (gateway["gateway_wss"], auth, ws, upload, context, pin)


def supervise(config, stream):
    jobs, images, network = prepare(config)
    if "--check" in sys.argv:
        print('{"ok": true}', flush=True)
        return
    stop = threading.Event()

    def watch_parent():
        # A closed pipe or a lost lease must also stop the worker if Node exits unexpectedly.
        for line in stream:
            if line.strip() != "alive":
                break
            renewed.set()
        stop.set()
        renewed.set()

    renewed = threading.Event()
    threading.Thread(target=watch_parent, daemon=True).start()
    for lane, job in enumerate(jobs, 1):
        if stop.is_set():
            break
        threading.Thread(target=replay, args=(lane, job, images[job[6]], network, config, stop),
                         daemon=True, name=f"aisf-{lane}").start()
    while not stop.is_set() and renewed.wait(65):
        renewed.clear()
    stop.set()


if __name__ == "__main__":
    try:
        supervise(json.loads(sys.stdin.readline()), sys.stdin)
    except transport.TLSConfigError as exc:
        emit(0, 0, "error", str(exc))
        sys.exit(1)
    except Exception as exc:
        emit(0, 0, "error", f"并发初始化失败（{type(exc).__name__}），请检查依赖、证书、账号及截图")
        sys.exit(1)
