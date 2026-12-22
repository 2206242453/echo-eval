"""Wireless ADB helpers. Guards against Git Bash/MSYS path mangling."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

SEC_CONTROL_TEST_RECEIVER = "com.huawei.aisf.voiceassistant/.runtime.SecControlTestReceiver"
ADB_DEVICE_LIST_TIMEOUT = 3.0
ADB_CONNECT_ATTEMPT_TIMEOUT = 5.0
ADB_CONNECT_RETRY_INTERVAL = 0.4


class AdbError(RuntimeError):
    pass


class AdbTimeoutError(AdbError):
    pass


@dataclass
class DeviceState:
    serial: str
    state: str

    @property
    def ok(self) -> bool:
        return self.state == "device"


def _adb_env() -> dict[str, str]:
    """Prevent MSYS/Git Bash from rewriting /sdcard paths passed to adb.exe."""
    env = os.environ.copy()
    env.setdefault("MSYS_NO_PATHCONV", "1")
    env.setdefault("MSYS2_ARG_CONV_EXCL", "*")
    return env


def _remote_arg(path: str) -> str:
    """Make a device POSIX path safer when a shell still mangles single-leading-slash paths."""
    if path.startswith("/") and not path.startswith("//"):
        return "/" + path  # //sdcard/... → one leading slash on device after some converters
    return path


class AdbClient:
    def __init__(self, serial: str, adb_path: str = "") -> None:
        self.serial = serial
        self.adb_bin = adb_path.strip() or shutil.which("adb") or ""
        if not self.adb_bin:
            raise AdbError(
                "未找到 adb。请安装 Android platform-tools 并加入 PATH，"
                "或在 configs/device.yaml 设置 adb.adb_path。"
            )

    def _base(self) -> list[str]:
        return [self.adb_bin, "-s", self.serial]

    def run(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        timeout: float | None = None,
        text: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.adb_bin, *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=text,
                timeout=timeout,
                env=_adb_env(),
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise AdbTimeoutError(f"adb 超时（超过 {e.timeout:g} 秒）: {' '.join(cmd)}") from e
        except FileNotFoundError as e:
            raise AdbError(f"无法启动 adb，找不到可执行文件: {self.adb_bin}") from e
        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise AdbError(f"adb 失败 ({proc.returncode}): {' '.join(cmd)}\n{err}")
        return proc

    def version(self) -> str:
        proc = self.run(["version"], check=True)
        return (proc.stdout or "").strip().splitlines()[0] if proc.stdout else ""

    def connect(self, timeout_sec: float = 15) -> DeviceState:
        hostport = self.serial
        deadline = time.monotonic() + timeout_sec
        last = None
        connect_detail = ""
        probe_error = ""
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = self.run(["connect", hostport], check=False,
                                  timeout=min(remaining, ADB_CONNECT_ATTEMPT_TIMEOUT))
                connect_detail = (result.stderr or result.stdout or "").strip()
            except AdbError as error:
                connect_detail = str(error)

            # Always check the result of the final attempt, even at the deadline.
            try:
                last = self.device_state()
            except AdbError as error:
                probe_error = str(error)
            else:
                probe_error = ""
                if last and last.ok:
                    return last

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(remaining, ADB_CONNECT_RETRY_INTERVAL))
        detail = last.state if last else "missing"
        diagnostics = [f"无线连接未就绪: {hostport} 当前状态={detail}。"]
        if connect_detail:
            diagnostics.append(f"adb connect: {connect_detail}")
        if probe_error:
            diagnostics.append(f"adb devices: {probe_error}")
        diagnostics.append("请确认设备与电脑同网、已开启无线调试，并在设备上允许调试。")
        raise AdbError("\n".join(diagnostics))

    def devices(self) -> list[DeviceState]:
        proc = self.run(["devices"], check=True, timeout=ADB_DEVICE_LIST_TIMEOUT)
        out: list[DeviceState] = []
        for line in (proc.stdout or "").splitlines()[1:]:
            line = line.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                out.append(DeviceState(serial=parts[0], state=parts[1]))
        return out

    def device_state(self) -> DeviceState | None:
        for d in self.devices():
            if d.serial == self.serial:
                return d
        return None

    def shell(
        self,
        remote_cmd: str,
        *,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        # Pass as one remote string so local shells do not split/convert pieces.
        return self.run(
            ["-s", self.serial, "shell", remote_cmd],
            check=check,
            timeout=timeout,
        )

    def shell_ok(self) -> bool:
        try:
            proc = self.shell("echo ok", check=True, timeout=10)
            return "ok" in (proc.stdout or "")
        except AdbError:
            return False

    def send_sec_control_text(self, text: str) -> None:
        """Send one utterance to the S50 text test receiver."""
        if not text.strip() or "\0" in text:
            raise AdbError("S50 文字指令为空或含有 NUL 字符")
        command = f"am broadcast -n {SEC_CONTROL_TEST_RECEIVER} --es text {shlex.quote(text)}"
        result = self.shell(command, timeout=10)
        output = "\n".join((result.stdout or "", result.stderr or "")).strip()
        if re.search(r"(?im)^\s*(?:error:|exception\b|security exception\b|securityexception\b)", output):
            raise AdbError(f"S50 文字接口调用失败: {output}")

    def read_secperf_logcat(self) -> str:
        result = self.run(
            ["-s", self.serial, "logcat", "-d", "-v", "threadtime", "-s", "SecPerf:V", "AISF_TEXT_TIMING:V", "*:S"],
            timeout=8,
            text=False,
        )
        return "\n".join(line for line in result.stdout.decode("utf-8", errors="replace").splitlines()
                         if not line.startswith("--------- "))

    def read_secperf_log(self) -> str:
        package = SEC_CONTROL_TEST_RECEIVER.split("/", 1)[0]
        try:
            result = self.run(
                ["-s", self.serial, "exec-out", "run-as", package, "cat", "files/secperf/secperf.log"],
                timeout=15,
                text=False,
            )
        except AdbError as app_error:
            try:
                result = self.run(
                    ["-s", self.serial, "exec-out", "cat", "/data/asr/secperf.log"], timeout=15, text=False,
                )
            except AdbError as system_error:
                raise AdbError(f"读取 SecPerf 失败：{app_error}\n备用日志路径：{system_error}") from system_error
        return result.stdout.decode("utf-8-sig", errors="replace")

    def read_voice_timing_log(self) -> str:
        result = self.run(
            ["-s", self.serial, "logcat", "-d", "-t", "2048", "-v", "threadtime", "-s",
             "AISF_VOICE_TIMING:V", "AISF_VOICE_TIMEING:V"],
            timeout=5,
            text=False,
        )
        return result.stdout.decode("utf-8", errors="replace")

    def device_system_time(self) -> datetime:
        """Read the device wall clock as a UTC datetime with subsecond precision."""
        proc = self.shell("date +%s.%N", timeout=5)
        stamp = (proc.stdout or "").strip()
        match = re.fullmatch(r"([0-9]+)\.([0-9]{9})", stamp)
        if match is None:
            raise AdbError(f"设备 date 未返回有效的亚秒系统时间: {stamp!r}")
        seconds, nanoseconds = map(int, match.groups())
        try:
            return datetime.fromtimestamp(seconds, timezone.utc).replace(
                microsecond=nanoseconds // 1000
            )
        except (OverflowError, OSError, ValueError) as e:
            raise AdbError(f"设备系统时间超出支持范围: {stamp!r}") from e

    def ensure_remote_dir(self, remote_dir: str) -> None:
        path = remote_dir.rstrip("/")
        self.shell(f'mkdir -p "{path}"', check=True, timeout=15)

    def screenrecord(self, remote_path: str, duration_sec: int) -> None:
        if duration_sec < 1:
            raise AdbError("duration_sec 必须 >= 1")
        dur = int(duration_sec)
        cmd = f'screenrecord --time-limit {dur} "{remote_path}"'
        self.shell(cmd, check=True, timeout=dur + 30)

    def screenrecord_start(
        self, remote_path: str, duration_sec: int, *, pid_file: str = ""
    ) -> subprocess.Popen[str]:
        """Start screenrecord in the background so host audio can play during capture."""
        if duration_sec < 1:
            raise AdbError("duration_sec 必须 >= 1")
        dur = int(duration_sec)
        remote_cmd = f"screenrecord --time-limit {dur} {shlex.quote(remote_path)}"
        if pid_file:
            # exec leaves the recorder running under the PID written by the shell.
            remote_cmd = f'printf "%s\\n" "$$" > {shlex.quote(pid_file)} && exec {remote_cmd}'
        cmd = [self.adb_bin, "-s", self.serial, "shell", remote_cmd]
        try:
            return subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=_adb_env(),
            )
        except OSError as e:
            raise AdbError(f"无法启动 screenrecord: {e}") from e

    def screenrecord_stop(self, proc: subprocess.Popen[str], *, remote_path: str, pid_file: str) -> bool:
        """Ask this device-side recorder to finalize the file before adb pull."""
        if proc.poll() is not None:
            return False
        self.shell(
            f"pid=$(cat {shlex.quote(pid_file)}) || exit 1; "
            'case "$pid" in ""|*[!0-9]*) exit 1;; esac; '
            '[ "$pid" -gt 1 ] && [ "$(cat /proc/$pid/comm)" = screenrecord ] || exit 1; '
            'tr "\\000" "\\n" < "/proc/$pid/cmdline" | '
            f"grep -Fqx -e {shlex.quote(remote_path)} || exit 1; "
            'kill -INT "$pid"',
            timeout=5,
        )
        return True

    def screenrecord_wait(
        self, proc: subprocess.Popen[str], *, duration_sec: int
    ) -> None:
        try:
            stdout, stderr = proc.communicate(timeout=int(duration_sec) + 30)
        except subprocess.TimeoutExpired as e:
            proc.kill()
            raise AdbError("screenrecord 等待超时") from e
        if proc.returncode != 0:
            err = (stderr or stdout or "").strip()
            raise AdbError(f"screenrecord 失败 ({proc.returncode}): {err}")

    def pull(self, remote_path: str, local_path: Path) -> Path:
        local_path = Path(local_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        # Prefer double-slash form for the remote arg when invoking Windows adb from MSYS.
        remote = _remote_arg(remote_path)
        self.run(
            ["-s", self.serial, "pull", remote, str(local_path)],
            check=True,
            timeout=120,
        )
        if not local_path.is_file() or local_path.stat().st_size <= 0:
            raise AdbError(f"pull 后本地文件无效: {local_path}")
        return local_path

    def rm_remote(self, remote_path: str) -> None:
        self.shell(f'rm -f "{remote_path}"', check=False, timeout=15)

    def has_screenrecord(self) -> bool:
        proc = self.shell("command -v screenrecord || which screenrecord", check=False)
        return bool((proc.stdout or "").strip())

    def press_home(self, *, timeout: float = 10) -> None:
        """Press Home (keycode 3) to return to the system launcher."""
        # Prefer numeric 3: some OEM builds are flaky with KEYCODE_HOME token
        # when the remote command is passed as a single adb shell argument.
        try:
            self.shell("input keyevent 3", check=True, timeout=timeout)
        except AdbError:
            self.shell("input keyevent KEYCODE_HOME", check=True, timeout=timeout)

    def force_stop(self, package: str, *, timeout: float = 15) -> None:
        """Stop the app process and remove its running activities."""
        pkg = (package or "").strip()
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+", pkg):
            raise AdbError(f"无效的 Android 包名: {pkg!r}")
        self.shell(f"am force-stop {pkg}", check=True, timeout=timeout)

    def tap(self, x: int, y: int, *, timeout: float = 10) -> None:
        self.shell(f"input tap {int(x)} {int(y)}", check=True, timeout=timeout)

    def wm_size(self, *, timeout: float = 10) -> str:
        """Return raw `wm size` output, e.g. 'Physical size: 1080x2340'."""
        proc = self.shell("wm size", check=False, timeout=timeout)
        return (proc.stdout or proc.stderr or "").strip()

    def screencap_png(self, local_path: Path, *, timeout: float = 30) -> Path:
        """Capture device screen to a local PNG via screencap -p + pull."""
        local_path = Path(local_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        remote = "/sdcard/echo_eval/pre_screencap.png"
        self.ensure_remote_dir("/sdcard/echo_eval")
        self.rm_remote(remote)
        self.shell(f'screencap -p "{remote}"', check=True, timeout=timeout)
        self.pull(_remote_arg(remote), local_path)
        self.rm_remote(remote)
        if not local_path.is_file() or local_path.stat().st_size <= 0:
            raise AdbError(f"screencap 后本地文件无效: {local_path}")
        return local_path

    def _shell_ok_text(
        self, remote_cmd: str, *, timeout: float = 30
    ) -> subprocess.CompletedProcess[str]:
        """Run shell; treat non-zero or Error/Exception in output as failure."""
        proc = self.shell(remote_cmd, check=False, timeout=timeout)
        out = f"{proc.stdout or ''}{proc.stderr or ''}"
        low = out.lower()
        bad = proc.returncode != 0 or "error:" in low or "exception" in low
        # monkey often prints "// Monkey aborted" on failure
        if "monkey aborted" in low or "no activities found" in low:
            bad = True
        if bad:
            raise AdbError(
                f"adb 失败 ({proc.returncode}): {self.adb_bin} -s {self.serial} "
                f"shell {remote_cmd}\n{(out or '').strip()}"
            )
        return proc

    def launch_package(self, package: str, *, prefer_settings_intent: bool = False) -> str:
        """
        Launch an app by package. Prefer am start; monkey is last resort
        (many OEMs return monkey exit 252 even for installed apps).
        Returns the successful command string.
        """
        pkg = (package or "").strip()
        if not pkg:
            raise AdbError("launch_package: package 为空")

        attempts: list[str] = []
        if prefer_settings_intent or pkg == "com.android.settings":
            attempts.append("am start -a android.settings.SETTINGS")
        attempts.append(
            "am start -a android.intent.action.MAIN "
            f"-c android.intent.category.LAUNCHER -p {pkg}"
        )

        errors: list[str] = []
        for cmd in attempts:
            try:
                self._shell_ok_text(cmd, timeout=30)
                return cmd
            except AdbError as e:
                errors.append(str(e))

        # Resolve launcher activity → am start -n
        try:
            proc = self.shell(
                f"cmd package resolve-activity --brief "
                f"-c android.intent.category.LAUNCHER {pkg}",
                check=False,
                timeout=20,
            )
            lines = [
                ln.strip()
                for ln in (proc.stdout or "").splitlines()
                if ln.strip() and not ln.strip().lower().startswith("priority=")
            ]
            component = ""
            for ln in reversed(lines):
                # e.g. com.android.settings/.Settings
                if "/" in ln and not ln.startswith("name="):
                    component = ln.split()[-1]
                    break
            if component and "/" in component:
                cmd = f"am start -n {component}"
                self._shell_ok_text(cmd, timeout=30)
                return cmd
            errors.append(f"无法解析启动 Activity: {(proc.stdout or '').strip()[:200]}")
        except AdbError as e:
            errors.append(str(e))

        # Last resort: monkey
        monkey = (
            f"monkey --pct-syskeys 0 -p {pkg} -c android.intent.category.LAUNCHER 1"
        )
        try:
            self._shell_ok_text(monkey, timeout=45)
            return monkey
        except AdbError as e:
            errors.append(str(e))

        hint = (
            f"无法启动包 {pkg}。请在设备上确认已安装，并用 "
            f"`adb shell pm list packages | findstr /i <关键词>` 核对包名，"
            f"然后改 configs/packages.yaml。"
        )
        raise AdbError(hint + "\n" + "\n---\n".join(errors[:3]))
