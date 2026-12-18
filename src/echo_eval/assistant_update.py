"""Install a single update for the existing S50 voice assistant via the local ADB client."""
from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError

from echo_eval.device.adb import AdbClient, AdbError, AdbTimeoutError
from echo_eval.device.logs import PACKAGE

MAX_APK_BYTES = 256 * 1024 * 1024


def verified_apk(file: Path, size: int, sha256: str) -> bool:
    if not 0 < size <= MAX_APK_BYTES or file.stat().st_size != size:
        return False
    digest = hashlib.sha256()
    with file.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != sha256:
        return False
    try:
        with zipfile.ZipFile(file) as archive:
            manifest = archive.getinfo("AndroidManifest.xml")
            return 0 < manifest.file_size <= 16 * 1024 * 1024
    except (zipfile.BadZipFile, KeyError):
        return False


def install_assistant(adb: AdbClient, apk: Path) -> tuple[str, str]:
    # Android enforces the expected package and the existing signing identity.
    # Never retry without --pkg, uninstall the old version, or permit a downgrade.
    try:
        result = adb.run(
            ["-s", adb.serial, "install", "-r", "--pkg", PACKAGE, str(apk)],
            check=False, text=False, timeout=180,
        )
    except AdbTimeoutError:
        return "unknown", "ADB 安装超过 180 秒，请在 S50 上核实版本后再操作。"
    except (AdbError, OSError):
        return "unknown", "未获取到安装结果，请检查 ADB 连接并核实 S50 上的版本。"
    output = ((result.stdout or b"") + b"\n" + (result.stderr or b"")).decode("utf-8", "replace")
    if result.returncode or not re.search(r"(?m)^Success\s*$", output):
        match = re.search(r"\b(INSTALL_(?:FAILED|PARSE_FAILED)_[A-Z_]+)\b", output)
        code = match[1] if match else ""
        if "specified package" in output or "inconsistent with" in output:
            reason = "安装包与 S50 语音助手包名不匹配"
        elif "Unknown option" in output or "unknown option" in output:
            reason = "当前 ADB 或系统不支持指定包名更新"
        else:
            reason = {
                "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "与已安装版本签名不兼容",
                "INSTALL_FAILED_VERSION_DOWNGRADE": "新 APK 版本低于设备当前版本",
                "INSTALL_FAILED_INSUFFICIENT_STORAGE": "S50 可用存储空间不足",
                "INSTALL_FAILED_USER_RESTRICTED": "设备限制了应用安装",
                "INSTALL_FAILED_INVALID_APK": "APK 无效或包名不符",
                "INSTALL_PARSE_FAILED_NO_CERTIFICATES": "无法验证 APK 签名",
            }.get(code, "安装失败，请检查 APK 及设备安装权限")
        if not code and ("offline" in output or "closed" in output or "no devices" in output):
            return "unknown", "ADB 连接中断，请在 S50 上核实安装结果。"
        return "failed", f"{reason}（{code}）" if code else reason
    try:
        info = adb.run(["-s", adb.serial, "shell", f"dumpsys package {PACKAGE}"], timeout=5, text=False)
        version = re.search(rb"(?m)^\s*versionName=([^\r\n]{1,100})", info.stdout or b"")
        if version:
            return "completed", "安装成功，当前版本 " + version[1].decode("utf-8", "replace").strip()
    except (AdbError, OSError):
        pass
    return "completed", "ADB 已确认安装成功，未读取到版本号。"


def perform_update(client, job: dict, adb: AdbClient, ip: str | None, log) -> tuple[str, str]:
    if job.get("s50Ip") != ip:
        return "failed", "目标 S50 地址已变化，未安装。"
    size, sha256 = job.get("size"), job.get("sha256")
    if type(size) is not int or not 0 < size <= MAX_APK_BYTES or not isinstance(sha256, str):
        return "failed", "安装包信息无效。"
    try:
        with TemporaryDirectory(prefix="echo-assistant-") as directory:
            apk = Path(directory) / "assistant.apk"
            log(f"正在下载语音助手更新包（{size} 字节）。")
            client.download(job, "assistant-apk", apk)
            if not verified_apk(apk, size, sha256):
                return "failed", "安装包格式、大小或 SHA-256 校验失败，未安装。"
            state = adb.device_state()
            if not state or not state.ok or state.serial != adb.serial:
                return "failed", "指定的 S50 已断开，未安装。"
            installed = adb.shell(f"pm path {PACKAGE}", timeout=5, check=False)
            if installed.returncode or not any(line.startswith("package:") for line in installed.stdout.splitlines()):
                return "failed", "未在目标设备上找到已安装的 S50 语音助手。"
            # Fail closed if the connection or exclusive reservation changed during download.
            if not client.post("assistant-install", id=job["id"], claimId=job["claimId"]).get("ok"):
                return "failed", "更新授权已过期或设备状态变化，未安装。"
            log(f"安装包校验通过，正在更新 S50（{adb.serial}）的语音助手。")
            return install_assistant(adb, apk)
    except (AdbError, UnicodeError):
        return "failed", "检查 S50 上已安装的语音助手失败，请检查 ADB。"
    except (URLError, TimeoutError):
        return "failed", "下载或确认更新时网络中断，未安装。"
    except OSError:
        return "failed", "读写临时安装包失败，请检查笔记本磁盘空间和权限。"
