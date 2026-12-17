import hashlib
import json
import shutil
import ssl
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

import pytest
from websockets.sync.server import serve

from echo_eval import cloud_transport, live_agent
from echo_eval.cloud_agent import CloudClient
from echo_eval.cloud_model_proxy import local_model_proxy
from echo_eval.cloud_transport import CHUNK_BYTES, WebSocketRpc, agent_origin


@contextmanager
def local_cloud(handler, tls=None):
    with serve(handler, "127.0.0.1", 0, ssl=tls) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            scheme = "wss" if tls else "ws"
            yield f"{scheme}://127.0.0.1:{server.socket.getsockname()[1]}"
        finally:
            server.shutdown()
            worker.join(timeout=2)


def reply(socket, request, *, status=200, **payload):
    socket.send(json.dumps({"type": "response", "id": request["id"], "status": status, **payload}))


def test_websocket_shares_one_connection_for_files_control_and_model(tmp_path):
    video = bytes(range(256)) * 1100
    dataset = "case_id\n语音\n".encode()
    token = "test-token" * 4
    job = {"id": "job_test", "claimId": "claim_test"}
    uploads = {}
    connections = []
    uploading = threading.Event()

    def gateway(socket):
        connections.append(socket.request.path)
        assert socket.request.headers["Authorization"] == f"Bearer {token}"
        assert socket.request.headers["X-Echo-Agent"] == "s50-site"
        socket.send(json.dumps({"type": "state", "ready": True}))
        partial = None
        for frame in socket:
            if isinstance(frame, bytes):
                assert frame[:16].hex() == partial["id"]
                assert len(frame[16:]) <= CHUNK_BYTES
                uploads[partial["path"]].extend(frame[16:])
                if len(uploads[partial["path"]]) == partial["length"]:
                    socket.send(json.dumps({"type": "state", "ready": False, "jobId": job["id"], "command": "pause"}))
                    uploading.set()
                continue
            request = json.loads(frame)
            assert request["type"] == "request"
            assert len(request["id"]) == 32
            if request["method"] == "PUT":
                uploads[request["path"]] = bytearray()
                if request["length"]:
                    assert request["length"] == len(video)
                    assert request["sha256"] == hashlib.sha256(video).hexdigest()
                    partial = request
                else:
                    assert request["sha256"] == hashlib.sha256(b"").hexdigest()
                    reply(socket, request, body={"ok": True})
            elif request.get("download"):
                reply(socket, request, binary=True)
                for chunk in (dataset[:8], dataset[8:]):
                    socket.send(bytes.fromhex(request["id"]) + chunk)
                socket.send(json.dumps({"type": "end", "id": request["id"]}))
            elif request["path"].endswith("/chat/completions"):
                assert request["path"] == "/api/agent/model/job_test/claim_test/chat/completions"
                assert request["body"] == {"messages": [{"content": "检查截图"}]}
                reply(socket, request, body={"choices": [{"message": {"content": "通过"}}]})
                reply(socket, partial, body={"ok": True})
            else:
                assert request["body"] == {"action": "heartbeat", "deviceOk": True}
                reply(socket, request, body={"ok": True})

    with local_cloud(gateway) as origin, closing(CloudClient(origin, "s50-site", token)) as client:
        assert client.post("heartbeat", deviceOk=True) == {"ok": True}
        revision, state = client.state()
        assert state["ready"] is True
        target = tmp_path / "dataset.csv"
        client.download(job, "dataset", target)
        assert target.read_bytes() == dataset
        evidence = tmp_path / "capture.mp4"
        evidence.write_bytes(video)
        empty = tmp_path / "empty.json"
        empty.touch()
        client.upload(job, "case-0", "empty.json", empty)
        with ThreadPoolExecutor(max_workers=1) as pool:
            upload = pool.submit(client.upload, job, "case-1", "capture.mp4", evidence)
            assert uploading.wait(timeout=2)
            client.wait_state(revision, timeout=2)
            assert client.state()[1]["command"] == "pause"
            assert not upload.done()
            with local_model_proxy(client, job) as (endpoint, model_token):
                assert endpoint.startswith("http://127.0.0.1:")
                assert model_token != token
                opener = build_opener(ProxyHandler({}))
                body = json.dumps({"messages": [{"content": "检查截图"}]}).encode()
                with pytest.raises(HTTPError) as unauthorized:
                    opener.open(Request(endpoint + "/chat/completions", data=body), timeout=2)
                assert unauthorized.value.code == 401
                with opener.open(Request(endpoint + "/chat/completions", data=body,
                                         headers={"Authorization": f"Bearer {model_token}"}), timeout=2) as response:
                    assert json.load(response)["choices"][0]["message"]["content"] == "通过"
            upload.result(timeout=2)
        assert connections == ["/ws/agent"]
        assert [bytes(item) for item in uploads.values()] == [b"", video]


def test_interrupted_download_does_not_replace_existing_file(tmp_path):
    sockets = []

    def gateway(socket):
        sockets.append(socket)
        request = json.loads(socket.recv(timeout=2))
        if len(sockets) == 1:
            reply(socket, request, binary=True)
            socket.send(bytes.fromhex(request["id"]) + b"partial")
            socket.close()
        else:
            reply(socket, request, body={"ok": True})

    with local_cloud(gateway) as origin, closing(CloudClient(origin, "s50-site", "test-token" * 4)) as client:
        target = tmp_path / "dataset.csv"
        target.write_bytes(b"old version")
        with pytest.raises(URLError):
            client.download({"id": "job_test", "claimId": "claim_test"}, "dataset", target)
        assert target.read_bytes() == b"old version"
        assert not list(tmp_path.glob("*.part"))
        assert client.post("heartbeat", deviceOk=True) == {"ok": True}
        assert len(sockets) == 2


def test_revoked_token_rejects_pending_websocket_rpc():
    def gateway(socket):
        socket.recv(timeout=2)
        socket.close(code=4003, reason="Agent access revoked")

    with local_cloud(gateway) as origin, closing(CloudClient(origin, "s50-site", "test-token" * 4)) as client:
        with pytest.raises(HTTPError) as unauthorized:
            client.post("heartbeat", deviceOk=True)
        assert unauthorized.value.code == 401


def test_progress_timeout_does_not_interrupt_the_model_or_reconnect():
    sockets = []
    progress_seen = threading.Event()
    model_seen = threading.Event()
    respond = threading.Event()

    def gateway(socket):
        sockets.append(socket)
        progress = json.loads(socket.recv(timeout=5))
        assert progress["body"]["action"] == "progress"
        progress_seen.set()
        model = json.loads(socket.recv(timeout=5))
        assert model["path"].endswith("/chat/completions")
        model_seen.set()
        assert respond.wait(timeout=5)
        reply(socket, progress, body={"late": True})
        reply(socket, model, body={"answer": "accepted"})
        heartbeat = json.loads(socket.recv(timeout=5))
        assert heartbeat["body"]["action"] == "heartbeat"
        reply(socket, heartbeat, body={"ok": True})

    with local_cloud(gateway) as origin, closing(WebSocketRpc(origin, {})) as transport:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                progress = pool.submit(transport.request, "POST", "/api/agent",
                                       body={"action": "progress"}, timeout=1)
                assert progress_seen.wait(timeout=5)
                model = pool.submit(transport.request, "POST", "/chat/completions", timeout=5)
                assert model_seen.wait(timeout=5)
                with pytest.raises(TimeoutError, match="响应超时"):
                    progress.result(timeout=5)
                respond.set()
                assert model.result(timeout=5) == {"answer": "accepted"}
            finally:
                respond.set()
        assert transport.request("POST", "/api/agent", body={"action": "heartbeat"}) == {"ok": True}
        assert len(sockets) == 1


def test_connection_is_reported_after_cloud_confirms_it():
    statuses = []
    request_seen = threading.Event()
    respond = threading.Event()
    online = threading.Event()

    def status(connected):
        statuses.append(connected)
        if connected:
            online.set()

    def gateway(socket):
        request = json.loads(socket.recv(timeout=5))
        request_seen.set()
        assert respond.wait(timeout=5)
        reply(socket, request, body={"ok": True})
        socket.recv(timeout=5)

    with local_cloud(gateway) as origin, closing(WebSocketRpc(origin, {}, on_connection=status)) as transport:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(transport.request, "POST", "/api/agent", timeout=5)
            try:
                assert request_seen.wait(timeout=5)
                assert statuses == []
            finally:
                respond.set()
            assert pending.result(timeout=5) == {"ok": True}
            assert online.wait(timeout=5)
            assert statuses == [True]


@pytest.mark.parametrize(("code", "reason", "expected"), [
    (4003, "private text from the peer", "关闭码 4003，云端拒绝 Agent 注册或撤销授权"),
    (1013, "Agent registration unavailable", "关闭码 1013，云端 Agent 注册暂不可用"),
])
def test_registration_close_preserves_error_and_safe_diagnostic(code, reason, expected):
    statuses = []
    details = []
    disconnected = threading.Event()

    def log_disconnect(detail):
        details.append(detail)
        disconnected.set()

    def gateway(socket):
        socket.close(code=code, reason=reason)

    with local_cloud(gateway) as origin, closing(WebSocketRpc(
        origin, {}, on_connection=statuses.append, on_disconnect=log_disconnect,
    )) as transport:
        with pytest.raises(URLError) as disconnected_request:
            transport.request("POST", "/api/agent", timeout=5)
        assert getattr(disconnected_request.value, "code", None) == (401 if code == 4003 else None)
        assert disconnected.wait(timeout=5)
        assert statuses == [False]
        assert details == [expected]

@pytest.mark.parametrize(("source", "origin"), [
    ("192.0.2.7", "wss://192.0.2.7:8780"),
    ("192.0.2.7:8888", "wss://192.0.2.7:8888"),
    ("cloud.example", "wss://cloud.example:8780"),
    ("2001:db8::1", "wss://[2001:db8::1]:8780"),
    ("127.0.0.2", "ws://127.0.0.2:8780"),
    ("localhost:8780", "ws://localhost:8780"),
    ("::1", "ws://[::1]:8780"),
    ("[::1]:18780", "ws://[::1]:18780"),
    ("ws://192.0.2.7:8780", "ws://192.0.2.7:8780"),
    ("http://192.0.2.7:8780/", "ws://192.0.2.7:8780"),
    ("https://example.invalid", "wss://example.invalid"),
    ("ws://127.0.0.1:18780", "ws://127.0.0.1:18780"),
    ("wss://[::1]:8780", "wss://[::1]:8780"),
])
def test_agent_origin_defaults_and_saved_addresses(source, origin):
    assert agent_origin(source) == origin


def test_invalid_ca_stops_wss_before_connecting_and_does_not_affect_ws(monkeypatch, tmp_path):
    attempts = []
    monkeypatch.setattr(cloud_transport, "ws_connect", lambda url, **opts: attempts.append((url, opts["ssl"])))
    monkeypatch.setenv("ECHO_EVAL_CA_FILE", str(tmp_path / "missing.crt"))
    with pytest.raises(URLError, match="无法加载根证书"):
        WebSocketRpc("192.0.2.7", {}).request("POST", "/api/agent")
    cloud_transport.connect("ws://localhost:8780/ws/agent")
    assert attempts == [("ws://localhost:8780/ws/agent", None)]


def test_wss_verifies_private_ca_and_server_name_on_both_channels(tmp_path, monkeypatch):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL is required for a temporary test CA")

    def generate(*args):
        subprocess.run([openssl, *args], cwd=tmp_path, check=True, capture_output=True)

    request = ("req", "-new", "-newkey", "rsa:2048", "-nodes")
    generate(*request, "-x509", "-days", "1", "-subj", "/CN=Local Test Root",
             "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-keyout", "root.key", "-out", "root.crt")
    generate(*request, "-subj", "/CN=Local Test Server", "-keyout", "server.key", "-out", "server.csr")
    (tmp_path / "extensions.cnf").write_text(
        "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\n", encoding="ascii")
    generate("x509", "-req", "-in", "server.csr", "-CA", "root.crt", "-CAkey", "root.key", "-CAcreateserial",
             "-days", "1", "-extfile", "extensions.cnf", "-out", "server.crt")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
    paths, logs = [], []

    def gateway(socket):
        paths.append(socket.request.path)
        if socket.request.path == "/ws/agent":
            reply(socket, json.loads(socket.recv(timeout=3)), body={"ok": True})
        else:
            socket.send('{"type":"ready"}')

    config = tmp_path / "device.json"
    config.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(live_agent._Session, "run", lambda self: logs.append("started"))
    monkeypatch.delenv("ECHO_EVAL_CA_FILE", raising=False)
    with local_cloud(gateway, tls) as origin, closing(CloudClient(origin, "s50", "test-token")) as client:
        with pytest.raises(URLError, match="证书校验失败"):
            client.post("heartbeat")
        monkeypatch.setenv("ECHO_EVAL_CA_FILE", str(tmp_path / "root.crt"))
        mismatch = origin.replace("127.0.0.1", "localhost")
        session = {"id": "test", "token": "private"}
        live_agent.run_live_session(mismatch, "s50", session, config, threading.Event(), logs.append)
        assert "证书校验失败" in "".join(logs) and "private" not in "".join(logs)
        assert not paths
        assert client.post("heartbeat") == {"ok": True}
        live_agent.run_live_session(origin, "s50", session, config, threading.Event(), logs.append)
        assert paths == ["/ws/agent", "/ws/live-agent"]
        assert "started" in logs
