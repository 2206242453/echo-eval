"""Outbound Windows/Linux executor for the single-site cloud control plane."""
from __future__ import annotations

import argparse
import errno
import hashlib
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit

from echo_eval.dialogue_log import upload_original_lines
from echo_eval.cloud_env_check import inspect_agent_environment
from echo_eval.assistant_update import perform_update
from echo_eval.cloud_model_proxy import local_model_proxy
from echo_eval.cloud_transport import AgentTLSError, WebSocketRpc, agent_origin
from echo_eval.cloud_tts_proxy import local_tts_proxy
from echo_eval.config import REPO_ROOT, apply_runtime_overrides, export_config_dict, load_config
from echo_eval.desktop_session import SESSION_ENV, check_stop, publish_status, wait_for_change
from echo_eval.device.adb import AdbClient, AdbError
from echo_eval.cloud_voice_assets import dataset_dir, scoring_progress, upload_reports, TURN_FILE
from echo_eval.device.app_cleanup import cleanup_interrupted_job
from echo_eval.live_agent import run_live_session, valid_session
from echo_eval.windows_paths import extend_windows_tool_path
from echo_eval.worker_lifetime import bind_windows_children

_worker_job_handle = None

TERMINAL = {"passed", "failed", "error", "skipped"}
MAX_EVIDENCE_BYTES = 256 * 1024 * 1024
HEARTBEAT_INTERVAL = 20
OFFLINE_GRACE_SECONDS = 60
RUN_CONFIRM_INTERVAL = 2
AGENT_TASK_IMAGE = re.compile(r"(?:initial|(?:initial|restore)-[0-9]{2}-0[1-4]|before-[0-9]{2,3}|"
                              r"step-(?:0[1-9]|1[0-9]|2[0-4])-attempt-0[1-4])\.png")
TOP_FILES = {"capture.mp4", "case.json", "precondition.json", "timeline.json", "run_meta.json",
             "evaluation.json", "report.md", "asr_summary.json", "latency_summary.json", "mos_summary.json"}
MEDIA_DIRS = {"frames", "steps", "asr_frames", "latency_frames", "mos_audio", "wake_check", "post_speech_frames"}
_last_adb_report: tuple[bool, str] | None = None


def agent_log(message: str, *, level: str = "INFO") -> None:
    token = os.environ.get("ECHO_EVAL_AGENT_TOKEN")
    if token:
        message = message.replace(token, "[已隐藏]")
    message = " ".join(message.split())[:600]
    try:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}][{level}] {message}", flush=True)
    except (OSError, UnicodeError):
        # Logging must not affect the device or cloud connection.
        pass


def cloud_error_detail(error: Exception) -> str:
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    return str(error)


def log_adb_status(ok: bool, detail: str) -> None:
    global _last_adb_report
    report = ok, detail
    if report != _last_adb_report:
        agent_log(f"S50 ADB {detail}", level="INFO" if ok else "WARN")
        _last_adb_report = report


def read_json(file: Path) -> dict:
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_json(file: Path, data: dict) -> None:
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


class CloudClient:
    endpoint = "/api/agent"

    def __init__(self, origin: str, agent_id: str, token: str):
        self._has_connected = False
        self.transport = WebSocketRpc(origin, {
            "Authorization": f"Bearer {token}", "X-Echo-Agent": agent_id,
        }, on_connection=self._log_connection, on_disconnect=self._log_disconnect)

    def _log_connection(self, connected: bool) -> None:
        if connected:
            agent_log("已重新连接云端 WebSocket。" if self._has_connected else "已连接云端 WebSocket。")
            self._has_connected = True

    @staticmethod
    def _log_disconnect(reason: str) -> None:
        agent_log(f"云端 WebSocket 已断开（{reason}）。", level="WARN")

    def post(self, action: str, **payload) -> dict:
        return self.transport.request("POST", self.endpoint, body={"action": action, **payload}, timeout=10)

    def download(self, job: dict, kind: str, dest: Path | None = None, name: str = "") -> dict:
        query = urlencode({"job": job["id"], "claim": job["claimId"], "kind": kind, "name": name})
        path = f"{self.endpoint}?{query}"
        if dest is None:
            return self.transport.request("GET", path, timeout=30)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with tmp.open("wb") as target:
                self.transport.request("GET", path, target=target, timeout=240 if kind == "assistant-apk" else 30)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        return {}

    def upload(self, job: dict, case_id: str, name: str, file: Path) -> None:
        query = urlencode({"job": job["id"], "claim": job["claimId"], "case": case_id, "name": name})
        digest = hashlib.sha256()
        length = 0
        with file.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                length += len(chunk)
                digest.update(chunk)
            stream.seek(0)
            response = self.transport.request("PUT", f"{self.endpoint}?{query}", source=stream,
                                              length=length, sha256=digest.hexdigest(), timeout=30)
            if not response.get("ok"):
                raise URLError("证据上传未确认")

    def model(self, job: dict, body: dict) -> dict:
        if needs_wake_only_model(job):
            body = {**body, "profile": "wake"}
        job_id = quote(job["id"], safe="")
        claim_id = quote(job["claimId"], safe="")
        path = f"{self.endpoint}/model/{job_id}/{claim_id}/chat/completions"
        return self.transport.request("POST", path, body=body, timeout=145)

    def state(self) -> tuple[int, dict]:
        return self.transport.state()

    def wait_state(self, revision: int, timeout: float) -> None:
        self.transport.wait_state(revision, timeout)

    def close(self) -> None:
        self.transport.close()


def sync_assets(client: CloudClient, job: dict, kind: str, root: Path) -> int:
    names = client.download(job, kind).get("files", [])
    for name in names:
        rel = PurePosixPath(name)
        dest = root.joinpath(*rel.parts)
        if rel.is_absolute() or ".." in rel.parts or not dest.resolve().is_relative_to(root.resolve()):
            raise ValueError("云端素材路径无效")
        client.download(job, kind, dest, name)
    return len(names)


def stopped_process(worker: subprocess.Popen) -> None:
    if worker.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(worker.pid), "/T", "/F"], capture_output=True, timeout=10)
    else:
        os.killpg(worker.pid, signal.SIGTERM)
    try:
        worker.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            raise RuntimeError("现场进程尚未停止，任务保留领用状态")
        os.killpg(worker.pid, signal.SIGKILL)
        worker.wait(timeout=5)


def cleanup_case_apps(folder: Path) -> None:
    for pending in (folder / "captures").glob("voice-*/voiceprint.pending"):
        from echo_eval.runner.voiceprint import restore_interrupted
        from echo_eval.runner.pc2_local import voice_serial_lock
        try:
            cfg = load_config(folder / "device.json")
            adb = AdbClient(cfg.adb.resolved_serial, cfg.adb.adb_path)
            with voice_serial_lock(adb.serial):
                restore_interrupted(adb, pending)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            agent_log(f"声纹开关恢复失败，请复查设备，{type(error).__name__}。", level="WARN")
    journal = folder / "case-apps.json"
    if journal.exists():
        try:
            cleanup_interrupted_job(str(folder / "device.json"), str(journal))
        except (AdbError, OSError, ValueError) as error:
            detail = str(error) if isinstance(error, (AdbError, OSError)) else type(error).__name__
            agent_log(f"现场应用清理失败：{detail}。", level="WARN")


def worker_error(log: Path) -> str | None:
    with log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - 16_384))
        lines = stream.read().decode("utf-8", errors="replace").splitlines()
    return next((detail.strip() for heading, detail in zip(lines, lines[1:]) if heading == "run: FAIL"), None)


def case_rows(client: CloudClient, job: dict, folder: Path, progress: dict, done: set[str], *, final: bool = False) -> list[dict]:
    results = []
    for row in progress.get("cases", []):
        case_id = row["case_id"]
        interrupted_voice = final and job.get("taskType") == "dialogue-voice" and row.get("run_dir")
        if case_id in done or (row.get("status") not in TERMINAL and not interrupted_voice):
            continue
        result = {key: row[key] for key in ("case_id", "name", "error", "started_at", "finished_at", "path_labels") if key in row}
        oversized = []
        run_dir = Path(row["run_dir"]).resolve() if row.get("run_dir") else None
        if run_dir and run_dir.is_dir() and run_dir.is_relative_to((folder / "captures").resolve()):
            for file in run_dir.rglob("*"):
                if not file.is_file() or file.is_symlink():
                    continue
                rel = file.relative_to(run_dir)
                legacy = rel.as_posix() in TOP_FILES or (
                    len(rel.parts) == 2 and rel.parts[0] in MEDIA_DIRS and file.suffix.lower() in {".jpg", ".jpeg", ".png", ".wav"}
                ) or re.fullmatch(r"utterance_logs/step-[1-9][0-9]*\.log", rel.as_posix()) is not None
                allowed = TURN_FILE.fullmatch(rel.as_posix()) if job.get("taskType") == "dialogue-voice" else legacy
                upload_name = rel.as_posix()
                if (job.get("taskType") == "dialogue-voice" and job.get("voiceCaseVideo") is True
                        and upload_name in ("screen/capture.mp4", "screen/capture-status.json")):
                    upload_name = file.name
                    allowed = True
                if allowed:
                    if file.stat().st_size > MAX_EVIDENCE_BYTES:
                        oversized.append(rel.as_posix())
                    else:
                        client.upload(job, case_id, upload_name, file)
                        if job.get("taskType") == "dialogue-voice" and file.name == "timeline.json":
                            try:
                                upload_original_lines(client, job, case_id, upload_name, file)
                            except OSError as error:
                                agent_log(f"APP 关键原行未回传（{type(error).__name__}），保留时间线。", level="WARN")
        if oversized:
            result["evidence_warning"] = f"以下证据超过上传上限，已保存在现场：{', '.join(oversized)}"
        status = row["status"]
        result["passed"] = status == "passed" if status in {"passed", "failed"} else None
        results.append(result)
    return results


def notify(client: CloudClient, action: str, job: dict, **fields) -> dict:
    return client.post(action, id=job["id"], claimId=job["claimId"], **fields)


def terminal_cloud_error(error: Exception) -> bool:
    return isinstance(error, HTTPError) and (error.code in (401, 403) or
                                             (error.code == 409 and not error.url.endswith("/ws/agent") and
                                              not stale_cloud_connection(error)))


def stale_cloud_connection(error: Exception) -> bool:
    body = getattr(error, "body", None)
    return isinstance(error, HTTPError) and error.code == 409 and isinstance(body, dict) and body.get("code") == "connection_stale"


def resumable_run(job: dict) -> bool:
    return job.get("resumableRun") is True and job.get("taskType") in (None, "sec-control")


def confirm_run(client: CloudClient, job: dict) -> str | None:
    reply = notify(client, "confirm-run", job, attempt=job["attempt"])
    if not (isinstance(reply, dict) and reply.get("ok") is True and reply.get("id") == job["id"] and
            reply.get("claimId") == job["claimId"] and type(reply.get("attempt")) is int and
            reply["attempt"] == job["attempt"] and "command" in reply and reply["command"] in (None, "pause", "stop")):
        raise URLError("云端未确认当前任务领用")
    return reply["command"]


def needs_wake_only_model(job: dict) -> bool:
    params = job.get("params") or {}
    return (job.get("backend") == "mock" and job.get("taskType") in (None, "sec-control")
            and params.get("wake_check_enabled") is True and params.get("wake_enabled") is not False
            and params.get("use_text_interface") is not True)


def configure_model_relay(job: dict, folder: Path, env: dict[str, str], relay: tuple[str, str] | None) -> None:
    if job.get("backend") != "vl" and not needs_wake_only_model(job):
        return
    if relay is None:
        raise RuntimeError("现场模型转发未启动")
    endpoint, token = relay
    model = folder / "relay-model.json"
    profiles = {"vl_eval": {
        "base_url": endpoint, "api_key": token, "model_id": "vl_eval", "timeout": 180, "max_retries": 1,
    }}
    if job.get("taskType") == "dialogue-voice" and job.get("audioMosModel"):
        profiles["audio_mos"] = dict(base_url=endpoint + "/audio-mos", api_key=token, api_format="dashscope",
                                     model_id=job["audioMosModel"], timeout=145)
        env["ECHO_EVAL_AUDIO_PROFILE"] = "audio_mos"
    write_json(model, {"models": profiles})
    env["VL_EVAL_CONFIG"] = str(model)
    no_proxy = ",".join(filter(None, (env.get("no_proxy"), env.get("NO_PROXY"), "localhost", "127.0.0.1")))
    env["no_proxy"] = env["NO_PROXY"] = no_proxy


def start_worker(client: CloudClient, job: dict, folder: Path, config_path: Path, marker: Path,
                 relay: tuple[str, str] | None = None, *, resources: ExitStack) -> subprocess.Popen:
    extension = job["extension"]
    voice = job.get("taskType") == "dialogue-voice"
    if not voice and extension not in (".csv", ".xlsx", ".xlsm", ".txt"):
        raise ValueError("评测集格式无效")
    dataset = folder / f"dataset{extension}"
    agent_log(f"任务 {job['id']}：正在下载评测集。")
    if voice:
        dataset = dataset_dir(client, job, folder) / "dataset.csv"
    else:
        client.download(job, "dataset", dataset)
    agent_log(f"任务 {job['id']}：已下载评测集。")
    cfg = apply_runtime_overrides(load_config(config_path), job.get("params") or {})
    cfg.capture.local_dir = str(folder / "captures")
    cfg.precondition.cache_dir = str(REPO_ROOT / "artifacts" / "precondition_cache")
    plays_voice = not voice and not cfg.run.use_text_interface
    if plays_voice and cfg.run.wake_enabled:
        agent_log(f"任务 {job['id']}：正在同步唤醒录音。")
        count = sync_assets(client, job, "wake", folder / "wake")
        agent_log(f"任务 {job['id']}：已同步唤醒录音 {count} 份。")
    library_root = folder / "tts"
    cfg.tts.library_dir = str(library_root)
    device = folder / "device.json"
    write_json(device, export_config_dict(cfg))
    env = {**os.environ, "ECHO_EVAL_PROGRESS_FILE": str(folder / "progress.json"),
           "ECHO_EVAL_PAUSE_FILE": str(folder / "pause"), "ECHO_EVAL_WAKE_DIR": str(folder / "wake"),
           "ECHO_EVAL_APP_CLEANUP_FILE": str(folder / "case-apps.json"),
           "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONPATH": str(REPO_ROOT / "src"), "PYTHONUNBUFFERED": "1"}
    env.pop("ECHO_EVAL_AGENT_TOKEN", None)
    env.pop("ECHO_EVAL_TTS_FETCH_URL", None)
    env.pop("ECHO_EVAL_TTS_FETCH_TOKEN", None)
    if plays_voice and cfg.tts.prefer_library:
        url, token = resources.enter_context(local_tts_proxy(client, job, library_root))
        env["ECHO_EVAL_TTS_FETCH_URL"] = url
        env["ECHO_EVAL_TTS_FETCH_TOKEN"] = token
    configure_model_relay(job, folder, env, relay)
    log_path = folder / "run.log"
    args = [sys.executable, "--internal-worker", str(log_path)] if getattr(sys, "frozen", False) else [
        sys.executable, "-B", "-m", "echo_eval",
    ]
    if voice:
        args = ([sys.executable, "--internal-voice", str(log_path)] if getattr(sys, "frozen", False)
                else [sys.executable, "-B", "-m", "echo_eval.runner.cloud_voice"])
        args.extend(["--data", str(dataset), "--config", str(device), "--output", str(folder / "captures")])
        if (job.get("params") or {}).get("dialogue_voiceprint") is True:
            args.append("--voiceprint")
            if job["params"].get("voiceprint_grouping") == "three-first":
                args.extend(["--voiceprint-grouping", "three-first"])
        adb_wake = (job.get("params") or {}).get("dialogue_adb_wake")
        if isinstance(adb_wake, bool):
            args.extend(["--wake-mode", "adb" if adb_wake else "voice"])
    else:
        args.extend(["run", "--config", str(device), "--excel", str(dataset), "--backend", job["backend"]])
    if case_ids := job.get("caseIds"):
        selection = folder / "case-ids.json"
        selection.write_text(json.dumps(case_ids, ensure_ascii=False), encoding="utf-8")
        args.extend(["--case-id", ",".join(case_ids)] if voice else ["--case-ids-file", str(selection)])
    elif job.get("caseId"):
        args.extend(["--case-id", job["caseId"]])
    supports_resume = resumable_run(job)
    command = confirm_run(client, job) if supports_resume else notify(client, "progress", job).get("command")
    if command == "stop":
        raise InterruptedError("开测前已请求停止")
    # The monitor confirms the assignment again after launch before allowing a
    # new case to start. The connection can change while spawning the worker.
    if command == "pause" or supports_resume:
        (folder / "pause").touch()
    check_stop()
    write_json(marker, {"job": job, "state": "executing", "parentBound": bool(_worker_job_handle)})
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    if os.name == "nt" and os.environ.get(SESSION_ENV):
        flags |= subprocess.CREATE_NO_WINDOW
    with log_path.open("ab") as log:
        worker = subprocess.Popen(args, cwd=REPO_ROOT, env=env, stdout=log, stderr=log,
                                  start_new_session=os.name != "nt",
                                  creationflags=flags)
    agent_log(f"任务 {job['id']}：执行进程已启动。详细执行日志 {log_path}。")
    return worker


def upload_results(client: CloudClient, job: dict, folder: Path, progress: dict, uploaded: set[str], *, final=False, live_versions=None) -> set[str]:
    if live_versions is not None:
        upload_reports(client, job, folder, live_versions=live_versions)
    rows = case_rows(client, job, folder, progress, uploaded, final=final)
    if rows:
        notify(client, "progress", job, results=rows)
        agent_log(f"任务 {job['id']}：云端已接收 {len(rows)} 条用例结果及其可上传证据。")
    return {row["case_id"] for row in rows}


def log_case_errors(job: dict, folder: Path, progress: dict, seen: set[str]) -> None:
    for row in progress.get("cases", []):
        case_id = row.get("case_id")
        if row.get("status") != "error" or not case_id or case_id in seen:
            continue
        seen.add(case_id)
        detail = str(row.get("error") or "")
        if detail.startswith("读取 S50 系统时间失败（"):
            label, _, reason = detail.partition("）：")
            if reason.startswith(("adb 超时", "adb 失败")):
                failure = reason.partition(":")[0]
            else:
                failure = "S50 未返回有效时间或无法读取"
            message = f"{label}）：{failure}"
        elif detail.startswith("设备系统时间回拨（"):
            message = detail.partition("，")[0] + "，无法对齐指令与录屏"
        elif row.get("phase") == "wake_failed":
            message = "语音唤醒失败，已跳过该用例"
        elif row.get("device_status") == "skipped":
            message = "用例预置条件未就绪，已跳过执行"
        elif row.get("judge_status") == "error":
            message = "判分阶段失败"
        else:
            message = "设备执行阶段失败"
        agent_log(f"任务 {job['id']}，用例 {case_id}：{message}。详细执行日志 {folder / 'run.log'}。", level="WARN")


def send_resumable_progress(client: CloudClient, job: dict, folder: Path, seen: set[str],
                            check_health: bool) -> tuple[bool, str] | None:
    health = None
    if check_health:
        ok, detail, s50_ip = check_device_status(folder / "device.json", reconnect=False)
        report_device(client, "heartbeat", ok, detail, s50_ip)
        health = ok, detail
    progress = read_json(folder / "progress.json")
    log_case_errors(job, folder, progress, seen)
    notify(client, "progress", job, progress=progress)
    return health


def upload_resumable_case(client: CloudClient, job: dict, folder: Path, uploaded: set[str]) -> set[str]:
    progress = read_json(folder / "progress.json")
    row = next((row for row in progress.get("cases", [])
                if row.get("status") in TERMINAL and row["case_id"] not in uploaded), None)
    return upload_results(client, job, folder, {"cases": [row]}, uploaded) if row is not None else set()


def monitor_resumable_worker(client: CloudClient, job: dict, folder: Path, worker: subprocess.Popen,
                             uploaded: set[str], logged_errors: set[str]) -> bool:
    pause_file = folder / "pause"
    revision = client.state()[0]
    next_control = next_sync = float("-inf")
    next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL
    confirmed = False
    offline_detail = None
    command = None
    device_ok, device_detail = True, ""
    stopped = False
    pending = {}
    sync_errors = {}

    def collect(operation: str) -> None:
        nonlocal device_ok, device_detail
        future = pending.pop(operation)
        try:
            result = future.result()
            if operation == "证据上传":
                uploaded.update(result)
            elif result is not None:
                device_ok, device_detail = result
                if confirmed:
                    status = "任务已暂停。" if command == "pause" else ("执行任务中。" if device_ok else device_detail)
                    publish_status("running", status,
                                   cloud_connected=True, device_ok=device_ok)
        except OSError as error:
            detail = cloud_error_detail(error)
            if sync_errors.get(operation) != detail:
                agent_log(f"任务 {job['id']}：{operation}失败，将重试（{detail}）。", level="WARN")
                sync_errors[operation] = detail
        else:
            if sync_errors.pop(operation, None):
                agent_log(f"任务 {job['id']}：已恢复{operation}。")

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="cloud-run-data") as data:
        try:
            while worker.poll() is None:
                check_stop()
                current_revision, state = client.state()
                if current_revision != revision and not state:
                    confirmed = False
                    pause_file.touch()
                    next_control = float("-inf")
                revision = current_revision
                if time.monotonic() >= next_control:
                    try:
                        new_command = confirm_run(client, job)
                        latest_revision, latest_state = client.state()
                        if new_command != "stop" and latest_revision != revision and not latest_state:
                            raise URLError("确认任务后，云端连接再次中断")
                    except (URLError, TimeoutError) as error:
                        pause_file.touch()
                        confirmed = False
                        if terminal_cloud_error(error):
                            raise
                        if stale_cloud_connection(error):
                            client.close()
                        detail = cloud_error_detail(error)
                        if offline_detail != detail:
                            agent_log(f"任务 {job['id']}：等待重连，当前用例收尾后暂停（{detail}）。", level="WARN")
                            publish_status("connecting", "任务等待重连，已保留现场进度。", device_ok=device_ok)
                            offline_detail = detail
                    else:
                        check_stop()
                        if new_command == "stop":
                            agent_log(f"任务 {job['id']}：收到云端停止指令，正在停止执行进程。")
                            stopped_process(worker)
                            cleanup_case_apps(folder)
                            stopped = True
                            break
                        newer_pause = (latest_revision != revision and latest_state.get("jobId") == job["id"]
                                       and latest_state.get("command") in ("pause", "stop"))
                        if newer_pause:
                            new_command = "pause"
                        if new_command == "pause":
                            pause_file.touch()
                        else:
                            pause_file.unlink(missing_ok=True)
                        if new_command != command or offline_detail is not None:
                            state_text = "已暂停。" if new_command == "pause" else "继续执行。"
                            agent_log(f"任务 {job['id']}：{state_text}")
                        if not confirmed or new_command != command:
                            status = "任务已暂停。" if new_command == "pause" else ("执行任务中。" if device_ok else device_detail)
                            publish_status("running", status,
                                           cloud_connected=True, device_ok=device_ok)
                        confirmed, offline_detail, command = True, None, new_command
                    next_control = time.monotonic() + RUN_CONFIRM_INTERVAL

                for operation, future in tuple(pending.items()):
                    if future.done():
                        collect(operation)
                now = time.monotonic()
                if confirmed and now >= next_sync:
                    next_sync = now + RUN_CONFIRM_INTERVAL
                    if "进度上报" not in pending:
                        check_health = now >= next_heartbeat
                        if check_health:
                            next_heartbeat = now + HEARTBEAT_INTERVAL
                        pending["进度上报"] = data.submit(send_resumable_progress, client, job, folder,
                                                          logged_errors, check_health)
                    if "证据上传" not in pending:
                        pending["证据上传"] = data.submit(upload_resumable_case, client, job, folder, uploaded.copy())
                deadline = min(next_control, next_sync) if confirmed else next_control
                wait_for_change(client, revision, max(0.0, deadline - time.monotonic()))
        except BaseException:
            stopped_process(worker)
            cleanup_case_apps(folder)
            raise
    for operation in tuple(pending):
        collect(operation)
    return stopped


def monitor_worker(client: CloudClient, job: dict, folder: Path, worker: subprocess.Popen,
                   uploaded: set[str], logged_errors: set[str] | None = None) -> bool:
    if logged_errors is None:
        logged_errors = set()
    if resumable_run(job):
        return monitor_resumable_worker(client, job, folder, worker, uploaded, logged_errors)
    pause_file = folder / "pause"
    last_progress = float("-inf")
    next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL
    last_claim_ack = time.monotonic()
    pending_upload = None
    live_versions = {} if job.get("taskType") == "dialogue-voice" else None
    stopped = False
    paused = False
    sync_error = None
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cloud-evidence") as uploads:
        try:
            while worker.poll() is None:
                check_stop()
                revision, state = client.state()
                command = state.get("command") if state.get("jobId") == job["id"] else None
                if command == "pause" or not state:
                    pause_file.touch()
                try:
                    if command != "stop" and time.monotonic() - last_progress >= 2:
                        last_progress = time.monotonic()
                        progress = read_json(folder / "progress.json")
                        log_case_errors(job, folder, progress, logged_errors)
                        response = notify(client, "progress", job, progress=progress,
                                          **scoring_progress(job, folder))
                        last_claim_ack = time.monotonic()
                        # Use the newest server state when a control event arrived during the RPC.
                        latest_revision, latest = client.state()
                        command = (latest.get("command") if latest_revision != revision and
                                   latest.get("jobId") == job["id"] else response.get("command"))
                        state = latest
                        if pending_upload is not None and pending_upload.done():
                            finished_upload, pending_upload = pending_upload, None
                            uploaded.update(finished_upload.result())
                        if command != "stop" and pending_upload is None and (live_versions is not None or any(
                            row.get("status") in TERMINAL and row["case_id"] not in uploaded
                            for row in progress.get("cases", [])
                        )):
                            pending_upload = uploads.submit(upload_results, client, job, folder, progress, uploaded.copy(),
                                                            live_versions=live_versions)
                        if sync_error:
                            agent_log(f"任务 {job['id']}：已恢复云端进度上报。")
                            sync_error = None
                    if command == "stop":
                        agent_log(f"任务 {job['id']}：收到云端停止指令，正在停止执行进程。")
                        stopped_process(worker)
                        cleanup_case_apps(folder)
                        stopped = True
                        break
                    if time.monotonic() >= next_heartbeat:
                        next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL
                        ok, detail, s50_ip = check_device_status(folder / "device.json", reconnect=False)
                        report_device(client, "heartbeat", ok, detail, s50_ip)
                        publish_status("running", "执行任务中。" if ok else detail,
                                       cloud_connected=True, device_ok=ok)
                    if state and paused != (command == "pause"):
                        paused = command == "pause"
                        agent_log(f"任务 {job['id']}：已暂停。" if paused else f"任务 {job['id']}：继续执行。")
                    if command != "pause" and state:
                        pause_file.unlink(missing_ok=True)
                    elif command == "pause":
                        pause_file.touch()
                except (URLError, TimeoutError) as error:
                    if terminal_cloud_error(error):
                        raise
                    pause_file.touch()
                    detail = cloud_error_detail(error)
                    if sync_error != detail:
                        agent_log(f"任务 {job['id']}：进度或证据上传中断，正在重试（{detail}）。", level="WARN")
                        sync_error = detail
                    if time.monotonic() - last_claim_ack >= OFFLINE_GRACE_SECONDS:
                        print("连续 60 秒无法向网站确认当前任务，停止现场执行并保留本地证据。", flush=True)
                        stopped_process(worker)
                        cleanup_case_apps(folder)
                        stopped = True
                        break
                wait_for_change(client, revision, max(0.0, last_progress + 2 - time.monotonic()))
        except BaseException:
            stopped_process(worker)
            cleanup_case_apps(folder)
            raise
        if pending_upload is not None:
            try:
                uploaded.update(pending_upload.result())
            except (URLError, TimeoutError) as error:
                agent_log(f"任务 {job['id']}：部分证据将在结束上报时重试（{cloud_error_detail(error)}）。", level="WARN")
    return stopped


def start_agent_task_worker(
    client: CloudClient, job: dict, folder: Path, config: Path, marker: Path, relay: tuple[str, str],
) -> subprocess.Popen:
    task = job.get("task")
    selection = job.get("selection")
    if selection is None and (not isinstance(task, str) or not task.strip() or len(task) > 1000):
        raise ValueError("无效的任务式评测目标")
    if selection is not None and (not isinstance(selection, dict) or selection.get("scope") not in ("app", "home", "settings")):
        raise ValueError("无效的任务式评测范围")
    if notify(client, "progress", job).get("command") == "stop":
        raise InterruptedError("开测前已请求停止")
    check_stop()
    input_file = folder / "task-input.json"
    events_file = folder / "events.jsonl"
    log_path = folder / "run.log"
    options = job.get("options") or {}
    if selection is not None:
        write_json(input_file, {**selection, **{key: options[key] for key in ("goal", "useTextInterface")
                                                 if key in options}})
    else:
        write_json(input_file, {"task": task})
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src"), "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
    if options.get("useTextInterface") is False:
        wake_dir = folder / "wake"
        if load_config(config).run.wake_enabled:
            sync_assets(client, job, "wake", wake_dir)
        env["ECHO_EVAL_WAKE_DIR"] = str(wake_dir)
    env.pop("ECHO_EVAL_AGENT_TOKEN", None)
    configure_model_relay(job, folder, env, relay)
    args = ([sys.executable, "--internal-agent-task", str(log_path)] if getattr(sys, "frozen", False)
            else [sys.executable, "-B", "-m", "echo_eval.runner.agent_task"])
    args += ["--run-dir", str(folder), "--config", str(config.resolve()),
             "--input-file", str(input_file), "--events-file", str(events_file)]
    write_json(marker, {"job": job, "state": "executing", "parentBound": bool(_worker_job_handle)})
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    if os.name == "nt" and os.environ.get(SESSION_ENV):
        flags |= subprocess.CREATE_NO_WINDOW
    with log_path.open("ab") as log:
        worker = subprocess.Popen(args, cwd=REPO_ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                  start_new_session=os.name != "nt", creationflags=flags)
    agent_log(f"任务 {job['id']}：任务式评测已启动。详细执行日志 {log_path}。")
    return worker


def read_agent_task_events(folder: Path) -> list[dict]:
    limit = 4 * 1024 * 1024
    try:
        with (folder / "events.jsonl").open("rb") as stream:
            payload = stream.read(limit + 1)
    except FileNotFoundError:
        return []
    if len(payload) > limit:
        raise ValueError("任务式评测事件文件超过大小限制")
    # An active worker can be writing the last event when the Agent polls.
    lines = payload.split(b"\n")[:-1]
    events = []
    for line in lines:
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("任务式评测事件格式无效")
        events.append(event)
    return events


def upload_agent_task_snapshot(client: CloudClient, job: dict, folder: Path, uploaded: set[str]) -> list[dict]:
    events = read_agent_task_events(folder)
    for event in events:
        if event.get("type") != "screenshot":
            continue
        image = event.get("image")
        if not isinstance(image, str) or not AGENT_TASK_IMAGE.fullmatch(image):
            raise ValueError("任务式评测截图名称无效")
        if image not in uploaded:
            client.upload(job, "agent-task", image, folder / image)
            uploaded.add(image)
    return events


def report_agent_task_progress(
    client: CloudClient, job: dict, folder: Path, uploaded: set[str], sent_count: int,
) -> tuple[int, str | None]:
    events = upload_agent_task_snapshot(client, job, folder, uploaded)
    payload = {"agentTaskEvents": events} if len(events) != sent_count else {}
    return len(events), notify(client, "progress", job, **payload).get("command")


def stop_agent_task_worker(worker: subprocess.Popen, folder: Path) -> None:
    (folder / "stop.requested").touch()
    try:
        worker.wait(timeout=2)
    except subprocess.TimeoutExpired:
        stopped_process(worker)


def monitor_agent_task_worker(
    client: CloudClient, job: dict, folder: Path, config: Path, worker: subprocess.Popen, uploaded: set[str],
) -> bool:
    sent_count = 0
    last_ack = time.monotonic()
    next_heartbeat = last_ack + HEARTBEAT_INTERVAL
    next_progress = last_ack
    pending = None
    progress_error = None
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-task-evidence") as transfers:
        try:
            while worker.poll() is None:
                check_stop()
                revision, state = client.state()
                command = state.get("command") if state.get("jobId") == job["id"] else None
                now = time.monotonic()
                if pending is not None and pending.done():
                    try:
                        sent_count, reported_command = pending.result()
                        command = command or reported_command
                        last_ack = now
                        progress_error = None
                    except (URLError, TimeoutError) as error:
                        if terminal_cloud_error(error):
                            raise
                        detail = cloud_error_detail(error)
                        if detail != progress_error:
                            agent_log(f"任务 {job['id']}：进度或截图上传中断，正在重试（{detail}）。", level="WARN")
                            progress_error = detail
                    pending = None
                    next_progress = now + 1
                if command == "stop" or now - last_ack >= OFFLINE_GRACE_SECONDS:
                    reason = "收到云端停止指令" if command == "stop" else "连续 60 秒未联系到云端"
                    agent_log(f"任务 {job['id']}：{reason}，正在停止现场执行。")
                    stop_agent_task_worker(worker, folder)
                    return True
                if pending is None and now >= next_progress:
                    pending = transfers.submit(report_agent_task_progress, client, job, folder, uploaded, sent_count)
                if now >= next_heartbeat:
                    next_heartbeat = now + HEARTBEAT_INTERVAL
                    ok, detail, s50_ip = check_device_status(config, reconnect=False)
                    try:
                        report_device(client, "heartbeat", ok, detail, s50_ip)
                    except (URLError, TimeoutError) as error:
                        if terminal_cloud_error(error):
                            raise
                    else:
                        publish_status("running", "执行任务式评测中。" if ok else detail,
                                       cloud_connected=True, device_ok=ok)
                wait_for_change(client, revision, 0.25)
        except BaseException:
            stop_agent_task_worker(worker, folder)
            raise
    return False


def finish_agent_task(
    client: CloudClient, job: dict, folder: Path, uploaded: set[str], assignment: dict,
) -> None:
    stopped = assignment.get("stopped", False)
    try:
        events = upload_agent_task_snapshot(client, job, folder, uploaded)
        notify(client, "finish", job, agentTaskEvents=events, exitCode=assignment.get("exitCode", 2),
               stopped=stopped, error=assignment.get("error"))
        return
    except HTTPError as error:
        if error.code not in (400, 413):
            raise
    except URLError:
        raise
    except TimeoutError:
        raise
    except (OSError, ValueError):
        pass
    # A locally corrupted screenshot or an invalid event cannot become valid by retrying.
    # Finish with the last published snapshot and keep the original evidence at the site.
    notify(client, "finish", job, exitCode=2, stopped=stopped,
           error="任务式评测证据无法完整上报，请查看现场日志。")


def run_agent_task_claim(
    client: CloudClient, assignment: dict, marker: Path, folder: Path, config: Path, *, recover: bool,
) -> None:
    job = assignment["job"]
    uploaded = set(assignment.get("uploadedImages", []))
    interrupted = False
    if assignment["state"] == "executing":
        if not recover and not assignment.get("parentBound"):
            raise RuntimeError("上次现场执行中断。确认旧进程退出后，使用 --recover-interrupted 上报结果。")
        assignment.update(state="finished", stopped=True, exitCode=2, error="现场执行器中断，保留已采集截图")
        write_json(marker, assignment)
        (folder / "relay-model.json").unlink(missing_ok=True)
    if assignment["state"] == "claimed":
        worker = None
        try:
            if job.get("backend") != "vl":
                raise ValueError("任务式评测需要视觉模型")
            with local_model_proxy(client, job) as relay:
                worker = start_agent_task_worker(client, job, folder, config, marker, relay)
                stopped = monitor_agent_task_worker(client, job, folder, config, worker, uploaded)
            assignment.update(state="finished", stopped=stopped, exitCode=worker.returncode, error=None)
        except InterruptedError as error:
            assignment.update(state="finished", stopped=True, exitCode=2, error=str(error))
        except (Exception, KeyboardInterrupt) as error:
            if worker is None and isinstance(error, (URLError, TimeoutError)):
                raise
            if worker is not None and worker.poll() is None:
                stopped_process(worker)
            interrupted = isinstance(error, KeyboardInterrupt)
            detail = "现场执行端已退出" if interrupted else f"现场执行异常（{type(error).__name__}），请查看现场日志"
            assignment.update(state="finished", stopped=interrupted, exitCode=2, error=detail)
            agent_log(f"任务 {job['id']}：{detail}。详细执行日志 {folder / 'run.log'}。", level="WARN")
        finally:
            if assignment["state"] == "finished":
                assignment["uploadedImages"] = sorted(uploaded)
                write_json(marker, assignment)
            (folder / "relay-model.json").unlink(missing_ok=True)
    try:
        finish_agent_task(client, job, folder, uploaded, assignment)
        marker.unlink(missing_ok=True)
        agent_log(f"任务 {job['id']}：已上报任务式评测结果及 {len(uploaded)} 张截图。")
    finally:
        if interrupted:
            raise KeyboardInterrupt


def run_claim(client: CloudClient, assignment: dict, marker: Path, config: Path, *, recover: bool) -> None:
    job = assignment["job"]
    folder = marker.parent / job["id"] / str(job["attempt"])
    if not folder.resolve().is_relative_to(marker.parent.resolve()):
        raise ValueError("任务路径无效")
    folder.mkdir(parents=True, exist_ok=True)
    if job.get("taskType") == "agent-task":
        run_agent_task_claim(client, assignment, marker, folder, config, recover=recover)
        return
    already_finished = assignment["state"] == "finished"
    if assignment["state"] == "executing":
        if not recover and not assignment.get("parentBound"):
            raise RuntimeError("上次现场执行中断。确认原执行器和子进程已退出后，使用 --recover-interrupted 上报中断结果。")
        agent_log(f"任务 {job['id']}：恢复上次中断的执行，保留已完成用例。", level="WARN")
        cleanup_case_apps(folder)
        assignment.update(state="finished", stopped=True, exitCode=2, error="现场执行器中断，保留已完成用例")
        write_json(marker, assignment)
        (folder / "relay-model.json").unlink(missing_ok=True)
    uploaded = set(assignment.get("uploadedCases", []))
    logged_errors: set[str] = set()
    interrupted = False
    if assignment["state"] == "claimed":
        worker = None
        try:
            use_model = job.get("backend") == "vl" or needs_wake_only_model(job)
            with ExitStack() as resources:
                relay = resources.enter_context(local_model_proxy(client, job)) if use_model else None
                worker = start_worker(client, job, folder, config, marker, relay, resources=resources)
                stopped = monitor_worker(client, job, folder, worker, uploaded, logged_errors)
            error = worker_error(folder / "run.log") if not stopped and worker.returncode not in (0, 1) else None
            if not stopped and worker.returncode not in (0, 1):
                cleanup_case_apps(folder)
            assignment.update(state="finished", stopped=stopped, exitCode=worker.returncode, error=error)
            if not stopped and worker.returncode not in (0, 1):
                agent_log(f"任务 {job['id']}：执行进程异常退出（退出码 {worker.returncode}）。"
                          f"详细执行日志 {folder / 'run.log'}。", level="WARN")
        except InterruptedError as error:
            assignment.update(state="finished", stopped=True, exitCode=2, error=str(error))
            agent_log(f"任务 {job['id']}：开测前已停止。")
        except (URLError, TimeoutError):
            raise
        except (Exception, KeyboardInterrupt) as error:
            if worker is not None and worker.poll() is None:
                stopped_process(worker)
                cleanup_case_apps(folder)
            interrupted = isinstance(error, KeyboardInterrupt)
            assignment.update(state="finished", stopped=interrupted, exitCode=2,
                              error="现场执行端已退出" if interrupted else str(error))
            if not interrupted:
                agent_log(f"任务 {job['id']}：现场执行异常（{type(error).__name__}）。"
                          f"详细执行日志 {folder / 'run.log'}。", level="WARN")
        finally:
            if assignment["state"] == "finished":
                assignment["uploadedCases"] = sorted(uploaded)
                write_json(marker, assignment)
            (folder / "relay-model.json").unlink(missing_ok=True)
    try:
        progress = read_json(folder / "progress.json")
        if not already_finished:
            log_case_errors(job, folder, progress, logged_errors)
        last_uploaded = upload_results(client, job, folder, progress, uploaded, final=True)
        if last_uploaded:
            uploaded.update(last_uploaded)
            assignment["uploadedCases"] = sorted(uploaded)
            write_json(marker, assignment)
        if job.get("taskType") == "dialogue-voice":
            upload_reports(client, job, folder)
        notify(client, "finish", job, progress=progress, exitCode=assignment.get("exitCode", 2),
               stopped=assignment.get("stopped", False), error=assignment.get("error"),
               **scoring_progress(job, folder))
        marker.unlink(missing_ok=True)
        final_status = "已停止" if assignment.get("stopped") else (
            "已结束" if assignment.get("exitCode") in (0, 1) else "异常结束"
        )
        agent_log(f"任务 {job['id']}：{final_status}，已上报状态并同步 {len(uploaded)} 条用例结果。")
    finally:
        if interrupted:
            raise KeyboardInterrupt


def _adb_endpoint_ip(serial: str) -> str | None:
    try:
        endpoint = urlsplit(f"//{serial}")
        if not endpoint.hostname or not endpoint.port or endpoint.username is not None or (
            endpoint.path or endpoint.query or endpoint.fragment
        ):
            return None
        ip = ipaddress.ip_address(endpoint.hostname)
    except ValueError:
        return None
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast:
        return None
    return str(ip).partition("%")[0]


def check_device_status(config: Path, *, reconnect: bool = True) -> tuple[bool, str, str | None]:
    try:
        settings = load_config(config).adb
        adb = AdbClient(settings.resolved_serial, adb_path=settings.adb_path)
        if reconnect:
            state = adb.device_state()
            if not state or not state.ok:
                state = adb.connect(timeout_sec=settings.connect_timeout_sec)
            serial = state.serial if state and state.ok else None
        else:
            result = adb.run(["-s", adb.serial, "get-state"], check=False, timeout=3)
            serial = adb.serial if result.returncode == 0 and result.stdout.strip() == "device" else None
    except (AdbError, OSError, ValueError) as error:
        detail = str(error) if isinstance(error, (AdbError, OSError)) else type(error).__name__
        log_adb_status(False, f"检查失败：{detail}")
        return False, f"现场设备不可用 ({type(error).__name__})", None
    if not serial:
        log_adb_status(False, "未就绪，正在等待设备连接。")
        return False, "S50 ADB 未连接", None
    log_adb_status(True, f"已就绪（{serial}）。")
    return True, "现场 S50 ADB 检查完成", _adb_endpoint_ip(serial)


def check_device(config: Path) -> tuple[bool, str]:
    ok, detail, _ = check_device_status(config)
    return ok, detail


def report_device(client: CloudClient, action: str, ok: bool, detail: str, s50_ip: str | None) -> dict:
    return client.post(action, deviceOk=ok, detail=detail, s50Ip=s50_ip if ok else None,
                       envCheckSupported=True, voiceBatch=os.name == "nt",
                       voiceprintBatch=os.name == "nt" and (REPO_ROOT / "artifacts" / "voiceprints").is_dir(),
                       agentTask=True, agentTaskCoverage=True, agentTaskOptions=True,
                       wakeCheckControl=True, resumableRun=True, liveExperience=True, assistantUpdateSupported=True)


def monitor_live_session(client: CloudClient, origin: str, agent_id: str, config: Path, session: dict) -> None:
    """Keep the normal control heartbeat while the idle Agent owns the live S50 session."""
    stop = threading.Event()
    worker = threading.Thread(target=run_live_session, args=(origin, agent_id, session, config, stop, agent_log),
                              name="echo-live", daemon=True)
    publish_status("running", "正在实时体验。", cloud_connected=True, device_ok=True)
    worker.start()
    heartbeat_at = time.monotonic() + HEARTBEAT_INTERVAL
    try:
        while not stop.is_set() and worker.is_alive():
            check_stop()
            revision, state = client.state()
            if state.get("liveSession") != session:
                break
            if time.monotonic() >= heartbeat_at:
                health = check_device_status(config, reconnect=False)
                report_device(client, "heartbeat", *health)
                heartbeat_at = time.monotonic() + HEARTBEAT_INTERVAL
            wait_for_change(client, revision, 0.25)
    finally:
        stop.set()
        worker.join(timeout=4)
        agent_log("已结束实时体验。")


def run_assistant_update(client: CloudClient, config: Path, update_id: str) -> None:
    job = client.post("assistant-claim", id=update_id).get("update")
    if not isinstance(job, dict) or job.get("id") != update_id or not job.get("claimId"):
        return
    publish_status("running", "正在更新 S50 语音助手。", cloud_connected=True, device_ok=True)
    try:
        settings = load_config(config).adb
        adb = AdbClient(settings.resolved_serial, adb_path=settings.adb_path)
        status, message = perform_update(client, job, adb, _adb_endpoint_ip(adb.serial), agent_log)
    except Exception as exc:
        status, message = "unknown", f"更新异常（{type(exc).__name__}），请在 S50 上核实版本。"
    agent_log(f"语音助手更新 {update_id}：{message}", level="INFO" if status == "completed" else "WARN")
    # Retry the receipt only. Never replay an install after a disconnect.
    for attempt in range(3):
        try:
            receipt = client.post("assistant-finish", id=update_id, claimId=job["claimId"], status=status, message=message)
            if not receipt.get("ok"):
                agent_log("云端未接受语音助手更新回执，请核实设备状态。", level="WARN")
            return
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(1)


def run_environment_check(client: CloudClient, config: Path, check_id: str) -> tuple[bool, str] | None:
    if not client.post("env-check-claim", checkId=check_id).get("ok"):
        return None
    agent_log("已领取云端环境检查，正在核对 S50 连接和现场工具。")
    try:
        report = inspect_agent_environment(config)
    except Exception as error:
        agent_log(f"现场环境检查异常（{type(error).__name__}）。", level="WARN")
        client.post("env-check-finish", checkId=check_id, items=[], error="现场 Agent 无法完成环境检查。")
        return None

    client.post("env-check-finish", checkId=check_id, items=report.items)
    failed = sum(not item["ok"] for item in report.items)
    agent_log(f"环境检查已上报，共 {len(report.items)} 项，{failed} 项未通过。")
    ok = report.ready_serial is not None
    detail = "现场 S50 ADB 检查完成" if ok else "S50 ADB 未连接，请查看环境检查结果。"
    report_device(client, "heartbeat", ok, detail, _adb_endpoint_ip(report.ready_serial) if report.ready_serial else None)
    return ok, detail


def main() -> None:
    parser = argparse.ArgumentParser(description="Echo Eval 现场执行 Agent")
    parser.add_argument("--cloud", default=os.environ.get("ECHO_EVAL_CLOUD_URL", ""),
                        help="云端地址，例如 wss://服务器IP:8780。可用 ECHO_EVAL_CA_FILE 指定可信的 PEM 根证书。")
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "configs" / "device.yaml")
    parser.add_argument("--work", type=Path, default=REPO_ROOT / "artifacts" / "agent")
    parser.add_argument("--recover-interrupted", action="store_true")
    args = parser.parse_args()
    try:
        origin = agent_origin(args.cloud)
    except ValueError as error:
        parser.error(str(error))
    token = os.environ.get("ECHO_EVAL_AGENT_TOKEN", "")
    if len(token) < 32:
        parser.error("ECHO_EVAL_AGENT_TOKEN 至少 32 字符")
    extend_windows_tool_path()
    agent_id = os.environ.get("ECHO_EVAL_AGENT_ID", "s50-site")
    client = CloudClient(origin, agent_id, token)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    marker = work / "active.json"
    # Exclusive local process lock, automatically released on process exit.
    with closing(client), (work / "agent.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            message = "此工作目录已有现场 Agent 在运行。请先停止原 Agent，再启动。"
            agent_log(message, level="WARN")
            publish_status("error", message)
            raise SystemExit(message) from None
        agent_log(f"启动现场 Agent {agent_id}。云端 {origin}，配置 {args.config.resolve()}，工作目录 {work}。")
        agent_log("正在检查 S50 ADB，并连接云端 WebSocket。")
        publish_status("connecting", "正在检查 S50 并连接云端。")
        global _worker_job_handle
        try:
            _worker_job_handle = bind_windows_children()
        except OSError as error:
            print(f"当前系统未允许绑定子进程，异常退出后需手动确认旧进程已退出：{error}", flush=True)
        recover_remote = args.recover_interrupted and not marker.exists()
        if recover_remote:
            agent_log("正在向云端查询上次未完成的任务。")
        next_heartbeat = 0.0
        last_env_check = None
        last_assistant_update = None
        last_live_id = None
        last_cloud_error = None
        ok = False
        while True:
            try:
                check_stop()
                if recover_remote:
                    job = client.post("recover").get("job")
                    last_cloud_error = None
                    if job:
                        write_json(marker, {"job": job, "state": "executing"})
                    recover_remote = False
                assignment = read_json(marker)
                if not assignment:
                    revision, state = client.state()
                    session = state.get("liveSession")
                    if valid_session(session):
                        # A stale control notification after the media channel
                        # closes must never restart a camera or replay speech.
                        if session["id"] != last_live_id:
                            last_live_id = session["id"]
                            monitor_live_session(client, origin, agent_id, args.config, session)
                            next_heartbeat = 0.0
                        else:
                            if time.monotonic() >= next_heartbeat:
                                report_device(client, "heartbeat", *check_device_status(args.config))
                                next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL
                            wait_for_change(client, revision, 0.5)
                        continue
                    update_id = state.get("assistantUpdateId")
                    if isinstance(update_id, str) and update_id and update_id != last_assistant_update:
                        last_assistant_update = update_id
                        run_assistant_update(client, args.config, update_id)
                        next_heartbeat = 0.0
                        continue
                    check_id = state.get("envCheckId")
                    if isinstance(check_id, str) and check_id and check_id != last_env_check:
                        last_env_check = check_id
                        health = run_environment_check(client, args.config, check_id)
                        if health is not None:
                            ok, detail = health
                            next_heartbeat = time.monotonic() + (HEARTBEAT_INTERVAL if ok else 3)
                            publish_status("running", "已连接云端，等待任务。" if ok else detail,
                                           cloud_connected=True, device_ok=ok)
                        continue
                    heartbeat_due = not state or time.monotonic() >= next_heartbeat
                    job = None
                    if heartbeat_due or state.get("ready"):
                        ok, detail, s50_ip = check_device_status(args.config)
                        if heartbeat_due or not ok:
                            report_device(client, "heartbeat", ok, detail, s50_ip)
                            last_cloud_error = None
                            revision, state = client.state()
                            if valid_session(state.get("liveSession")):
                                continue
                            if state.get("assistantUpdateId") and state["assistantUpdateId"] != last_assistant_update:
                                continue
                            check_id = state.get("envCheckId")
                            if isinstance(check_id, str) and check_id and check_id != last_env_check:
                                continue
                        publish_status("running", "已连接云端，等待任务。" if ok else detail,
                                       cloud_connected=True, device_ok=ok)
                        next_heartbeat = time.monotonic() + (HEARTBEAT_INTERVAL if ok else 3)
                        if ok and state.get("ready"):
                            job = report_device(client, "claim", ok, detail, s50_ip).get("job")
                    if not job:
                        wait_for_change(client, revision, max(0, next_heartbeat - time.monotonic()))
                        continue
                    assignment = {"job": job, "state": "claimed"}
                    write_json(marker, assignment)
                    agent_log(f"已领取任务 {job['id']}，第 {job['attempt']} 次执行。")
                run_claim(client, assignment, marker, args.config, recover=args.recover_interrupted)
                last_cloud_error = None
                next_heartbeat = 0.0
            except KeyboardInterrupt:
                agent_log("现场 Agent 已停止。")
                return
            except (URLError, TimeoutError) as error:
                stale_connection = stale_cloud_connection(error)
                if stale_connection:
                    client.close()
                if isinstance(error, HTTPError) and error.code == 409 and terminal_cloud_error(error):
                    previous = read_json(marker).get("job")
                    if previous:
                        try:
                            current = client.post("recover").get("job")
                        except (URLError, TimeoutError) as check_error:
                            if terminal_cloud_error(check_error):
                                raise
                            time.sleep(3)
                            continue
                        if not current or current.get("claimId") != previous.get("claimId"):
                            print("旧任务领用已结束，保留本地证据，等待领取新任务。", flush=True)
                            marker.unlink(missing_ok=True)
                            continue
                if terminal_cloud_error(error):
                    message = f"云端拒绝请求（{error.code}），请核对认证或任务领用状态"
                    agent_log(message, level="WARN")
                    publish_status("error", message, device_ok=ok)
                    raise SystemExit(message) from error
                detail = cloud_error_detail(error)
                if stale_connection:
                    message = "云端连接已更新，正在重新确认任务。"
                    status = message
                elif isinstance(error, HTTPError) and error.code == 409:
                    message = "同一 ID 的 Agent 已在线，等待原连接断开。"
                    status = "等待原连接断开。"
                else:
                    message = f"云端暂不可用，保留现场进度并重试（{detail}）。"
                    status = error.reason if isinstance(error, AgentTLSError) else "云端暂不可用，正在重试。"
                if message != last_cloud_error:
                    agent_log(message, level="WARN")
                    last_cloud_error = message
                publish_status("connecting", status, device_ok=ok)
                time.sleep(3)


if __name__ == "__main__":
    main()
