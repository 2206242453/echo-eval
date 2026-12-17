"""Persist the Windows Agent settings and derive its local device config."""
from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from ctypes import wintypes
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from echo_eval.cloud_transport import agent_origin, normalize_host
from echo_eval.config import dialogue_quiet_seconds, dialogue_video_enabled, AppConfig, export_config_dict, load_config


@dataclass
class DesktopSettings:
    cloud_address: str = ""
    agent_id: str = ""
    token: str = field(default="", repr=False)
    device_host: str = ""
    device_port: int = 5555
    adb_path: str = ""
    ffmpeg_path: str = ""
    scrcpy_path: str = ""
    dialogue_case_video: bool = True
    dialogue_reply_quiet_sec: int = 5
    ca_file: str = ""


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    error = "无法使用 Windows 加密 Agent 令牌。" if protect else "无法使用当前 Windows 账户解密 Agent 令牌，请重新粘贴云端令牌。"
    if os.name != "nt" or not data:
        raise ValueError(error)
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    operation.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob)]
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    input_buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = _DataBlob(len(data), input_buffer)
    result = _DataBlob()
    try:
        # Use the current user scope and suppress the Windows credential dialog.
        if not operation(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(result)):
            raise ValueError(error)
        return ctypes.string_at(result.data, result.size)
    finally:
        if protect:
            ctypes.memset(input_buffer, 0, len(data))
        if result.data:
            if not protect:
                ctypes.memset(result.data, 0, result.size)
            kernel32.LocalFree(result.data)


def _device_host(value: str) -> str:
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return normalize_host(host)
    except (ValueError, UnicodeError):
        raise ValueError("S50 地址无效，请单独填写 IP 或主机名，并在端口栏填写端口。") from None


def _validate(settings: DesktopSettings) -> DesktopSettings:
    dialogue_quiet_seconds(settings.dialogue_reply_quiet_sec)
    dialogue_video_enabled(settings.dialogue_case_video)
    cloud_address = agent_origin(settings.cloud_address)
    agent_id = settings.agent_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", agent_id):
        raise ValueError("Agent ID 无效，请填写云端生成的设备 ID。")
    token = settings.token.strip()
    if not 32 <= len(token) <= 505 or not all(32 <= ord(char) < 127 for char in token):
        raise ValueError("Agent 令牌无效，请粘贴云端生成的完整令牌。")
    device_host = _device_host(settings.device_host)
    port = str(settings.device_port).strip()
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("S50 端口须为 1 到 65535 之间的整数。")
    return replace(settings, cloud_address=cloud_address, agent_id=agent_id, token=token, device_host=device_host,
                   device_port=int(port), adb_path=settings.adb_path.strip(), ffmpeg_path=settings.ffmpeg_path.strip(),
                   scrcpy_path=settings.scrcpy_path.strip(), ca_file=settings.ca_file.strip())


def _basis(root: Path) -> AppConfig | None:
    for name in ("device.yaml", "device.yaml.example"):
        source = root / "configs" / name
        if source.is_file():
            try:
                return load_config(source)
            except Exception:
                raise ValueError(f"无法读取现有设备配置 configs/{name}，请检查 YAML 文件格式。") from None
    return None


def _device_defaults(root: Path) -> DesktopSettings:
    cfg = _basis(root)
    if cfg is None:
        return DesktopSettings()
    host, port = "", 5555
    if cfg.path.name == "device.yaml":
        host, port = cfg.adb.host.strip(), cfg.adb.port
        endpoint = cfg.adb.serial or host
        try:
            host = _device_host(endpoint)
        except ValueError:
            try:
                address = urlsplit(f"//{endpoint}")
                host, port = _device_host(address.hostname or ""), address.port or port
            except ValueError:
                pass
    return DesktopSettings(device_host=host, device_port=port, adb_path=cfg.adb.adb_path,
                           ffmpeg_path=cfg.capture.ffmpeg_path, scrcpy_path=cfg.capture.scrcpy_path,
                           dialogue_case_video=cfg.capture.dialogue_case_video,
                           dialogue_reply_quiet_sec=cfg.capture.dialogue_reply_quiet_sec)


def _legacy_connection(file: Path, settings: DesktopSettings) -> DesktopSettings:
    if not file.is_file():
        return settings
    try:
        nodes = ET.parse(file).getroot()
        # Export-Clixml adds a default PowerShell namespace.
        server = nodes.findtext(".//{*}S[@N='Server']") or ""
        agent_id = nodes.findtext(".//{*}S[@N='UserName']") or ""
        password = nodes.findtext(".//{*}SS[@N='Password']") or ""
        if not server or not agent_id or not password:
            raise ValueError
        token = _dpapi(bytes.fromhex(password), protect=False).decode("utf-16-le")
    except (ET.ParseError, OSError, ValueError):
        raise ValueError("无法读取旧版 Agent 配置，请重新填写云端地址和令牌。") from None
    try:
        cloud_address = agent_origin(server)
    except ValueError:
        # An old SSH tunnel target is not a WebSocket address.
        cloud_address = ""
    return replace(settings, cloud_address=cloud_address, agent_id=agent_id, token=token)


def load_desktop_settings(root: Path) -> DesktopSettings:
    runtime = root / ".runtime"
    store = runtime / "desktop-settings.json"
    if not store.is_file():
        return _legacy_connection(runtime / "agent-settings.xml", _device_defaults(root))
    try:
        fields = json.loads(store.read_text(encoding="utf-8"))
        if not isinstance(fields, dict) or fields.pop("version", None) != 1 or "token" in fields:
            raise ValueError
        protected = base64.b64decode(fields.pop("encrypted_token"), validate=True)
        if "dialogue_case_video" not in fields or "dialogue_reply_quiet_sec" not in fields:
            defaults = _device_defaults(root)
            fields.setdefault("dialogue_case_video", defaults.dialogue_case_video)
            fields.setdefault("dialogue_reply_quiet_sec", defaults.dialogue_reply_quiet_sec)
        settings = DesktopSettings(**fields)
    except (OSError, KeyError, TypeError, ValueError):
        raise ValueError("无法读取现场端配置，请重新保存连接参数。") from None
    token = _dpapi(protected, protect=False).decode("utf-8", errors="replace")
    try:
        return _validate(replace(settings, token=token))
    except (AttributeError, TypeError):
        raise ValueError("无法读取现场端配置，请重新保存连接参数。") from None


def _write_json(file: Path, data: dict) -> None:
    temporary = None
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent,
                                         prefix=f"{file.stem}-", suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            json.dump(data, output, ensure_ascii=False, indent=2)
        temporary.replace(file)
    except OSError:
        raise ValueError("无法写入现场端配置，请检查应用目录的写入权限。") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_desktop_settings(root: Path, settings: DesktopSettings) -> DesktopSettings:
    normalized = _validate(settings)
    fields = asdict(normalized)
    protected = _dpapi(fields.pop("token").encode("utf-8"), protect=True)
    _write_json(root / ".runtime" / "desktop-settings.json", {
        "version": 1, **fields, "encrypted_token": base64.b64encode(protected).decode("ascii"),
    })
    return normalized


def desktop_device_config(root: Path) -> Path:
    settings = load_desktop_settings(root)
    host = _device_host(settings.device_host)
    cfg = _basis(root)
    if cfg is None:
        raise ValueError("未找到设备配置模板，请重新安装现场端。")
    cfg.adb.host = f"[{host}]:{settings.device_port}" if ":" in host else host
    cfg.adb.port = settings.device_port
    cfg.adb.serial = None
    cfg.adb.adb_path = settings.adb_path
    cfg.capture.ffmpeg_path = settings.ffmpeg_path
    cfg.capture.scrcpy_path = settings.scrcpy_path
    cfg.capture.dialogue_case_video = settings.dialogue_case_video
    cfg.capture.dialogue_reply_quiet_sec = settings.dialogue_reply_quiet_sec
    target = root / ".runtime" / "desktop-device.json"
    _write_json(target, export_config_dict(cfg))
    return target
