"""Opt-in S50 debug APK enrollment. Registration PCM stays off the command line and out of reports."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import subprocess
import time
import wave
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from echo_eval.device.logs import receipt_fields, write_json
from echo_eval.runner import progress

PACKAGE = "com.huawei.aisf.voiceassistant"
HELPER = PACKAGE + ".login.S50Voiceprint"
DEX = Path(__file__).with_name("s50_voiceprint.dex")
MAX_BINDING_BYTES = 48 * 1024  # AISF12 ConvAI limit for the encoded voiceprint_id array.
FRAMES = 160_000
MIN_FRAMES = 128_000
EGYPT_LOCALES = {"en": "en-US", "ar": "ar-EG"}


def batch_language(cases):
    languages = {str(row.metadata.get("language") or "").strip().lower().replace("_", "-").split("-")[0]
                 for case in cases for row in case.rounds}
    if len(languages) != 1 or not languages <= {"zh", "en", "ar", ""}:
        raise ValueError("声纹批次需使用同一种语言，支持中文、英语或埃及阿语")
    return languages.pop()


def speaker(case):
    names = {str(r.metadata.get("reference_voice") or r.metadata.get("speaker_id") or "").strip()
             for r in case.rounds}
    if len(names) != 1 or not re.fullmatch(r"[\w-][\w. -]{0,119}", next(iter(names))):
        raise ValueError(f"用例 {case.case_id} 需使用同一位说话人并提供有效的 reference_voice 或 speaker_id")
    return next(iter(names))


def plan_groups(cases, strategy="auto", *, capacity=32):
    """Use the fewest groups allowed by the installed member store, retaining input order within each group."""
    names = list(dict.fromkeys(map(speaker, cases)))
    if not names or strategy not in ("auto", "balanced", "three-first") or capacity not in (3, 32):
        raise ValueError("缺少说话人或声纹分组方式无效")
    limit = capacity if strategy == "auto" else 3
    count = (len(names) + limit - 1) // limit
    base, remainder = divmod(len(names), count)
    groups = []
    start = 0
    for index in range(count):
        size = 3 if strategy == "three-first" else base + int(index < remainder)
        groups.append(tuple(names[start:start + size]))
        start += size
    return groups


def binding_groups(groups, sizes):
    """Keep archive boundaries and speaker order. Sizes include JSON string quotes."""
    planned, encoded = [], []
    for group in groups:
        batch, used = [], 2  # opening and closing brackets
        for name in group:
            size = sizes.get(name, 0)
            if size <= 2 or size + 2 > MAX_BINDING_BYTES:
                raise ValueError("声纹编码长度缺失或单条超过云端 48 KiB 限制")
            if used + size + bool(batch) > MAX_BINDING_BYTES:
                planned.append(tuple(batch))
                encoded.append(used)
                batch, used = [], 2
            used += size + bool(batch)
            batch.append(name)
        planned.append(tuple(batch))
        encoded.append(used)
    return planned, encoded


def grouped(cases, groups):
    ranks = {name: index for index, group in enumerate(groups) for name in group}
    return sorted(cases, key=lambda case: ranks[speaker(case)])


def samples(cases, directory):
    """Only explicitly staged reference recordings are eligible, never the evaluated questions."""
    root = Path(directory).resolve()
    voices = {}
    for case in cases:
        name = speaker(case)
        row = case.rounds[0]
        if name in voices:
            continue
        path = root / (name + ".wav")
        if not path.is_file() or path.resolve().parent != root:
            raise ValueError(f"第 {row.source_row} 行未匹配到本地声纹注册 WAV")
        try:
            with wave.open(str(path), "rb") as wav:
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                    raise ValueError("注册 WAV 需要 16 kHz 单声道 16 bit PCM")
                frames = min(wav.getnframes(), FRAMES)
                pcm = wav.readframes(frames)
        except (wave.Error, EOFError, OSError) as exc:
            raise ValueError(f"第 {row.source_row} 行注册 WAV 读取失败") from exc
        if frames < MIN_FRAMES or len(pcm) != frames * 2 or not any(pcm):
            raise ValueError(f"第 {row.source_row} 行注册音频不足 8 秒、不完整或全为静音")
        voices[name] = pcm
    result = {name: ("Echo" + hashlib.sha256(pcm).hexdigest()[:16], pcm) for name, pcm in voices.items()}
    if not result or len({alias for alias, _ in result.values()}) != len(result):
        raise ValueError("未提供说话人或不同说话人的声纹注册音频重复")
    return result


@dataclass(frozen=True)
class State:
    enabled: bool
    members: int
    supplied: int
    aliases: tuple


def parse_state(output):
    match = re.search(r"^STATE (true|false) (\d+) (\d+)(?: ([A-Za-z0-9,]*))?\r?$", output, re.M)
    if not match:
        raise RuntimeError("S50 声纹成员状态缺失")
    aliases = tuple(filter(None, (match[4] or "").split(",")))
    return State(match[1] == "true", int(match[2]), int(match[3]), aliases)


class S50:
    def __init__(self, adb):
        self.adb = adb
        self.name = "cache/echo-vp-" + secrets.token_hex(8) + ".dex"

    def transfer(self, command, data=b"", timeout=30):
        # Some Windows ADB builds transform binary stdin even with shell -T.
        if data:
            command = "base64 -d | " + command
            data = base64.b64encode(data) + b"\n"
        proc = subprocess.run([self.adb.adb_bin, "-s", self.adb.serial, "shell", "-T", command],
                              input=data, capture_output=True, timeout=timeout)
        output = proc.stdout.decode("utf8", "replace")
        # SDK diagnostics can include device identifiers. Only surface the typed receipt.
        receipt = re.search(r"^ENROLL ([A-Z_]+) (-?\d+) (-?\d+)\r?$", output, re.M)
        if receipt:
            print(f"S50 声纹注册 {receipt[1]}，HTTP {receipt[2]}，业务码 {receipt[3]}", flush=True)
        if proc.returncode:
            if receipt and receipt.groups() == ("NONE", "201", "0"):
                raise RuntimeError("云端声纹注册成功，但本机保存未确认，请检查 S50 成员库")
            reason = re.search(r"^FAIL (\w+)\r?$", output, re.M)
            raise RuntimeError("S50 声纹操作失败，" + (reason[1] if reason else "请检查调试 APK 和 ADB"))
        return output

    @contextmanager
    def installed(self):
        apk = self.adb.shell("pm path " + PACKAGE, timeout=8).stdout.strip()
        if not re.fullmatch(r"package:/data/app/[\w./=+~-]+/base\.apk", apk):
            raise RuntimeError("未找到受支持的 S50 语音助手 APK")
        path = f"/data/user/0/{PACKAGE}/{self.name}"
        self.command = f"run-as {PACKAGE} env CLASSPATH={path}:{apk[8:]} app_process / {HELPER} "
        try:
            self.transfer(f"run-as {PACKAGE} sh -c 'cat > {self.name} && chmod 400 {self.name}'", DEX.read_bytes())
            digest = self.adb.shell(f"run-as {PACKAGE} sha256sum {self.name}", timeout=8).stdout
            if not digest.startswith(hashlib.sha256(DEX.read_bytes()).hexdigest() + " "):
                raise RuntimeError("S50 声纹工具传输校验失败")
            yield self
        finally:
            self.adb.shell(f"run-as {PACKAGE} unlink {self.name}", check=False, timeout=8)

    def capacity(self):
        result = self.transfer(self.command + "capacity")
        match = re.search(r"^CAPACITY (3|32)\r?$", result, re.M)
        if not match:
            raise RuntimeError("未确认助手声纹库容量")
        return int(match[1])

    def sizes(self, key):
        output = self.transfer(self.command + "sizes " + key, timeout=90)
        return {alias: int(size) for alias, size in re.findall(
            r"^SIZE (Echo[0-9a-f]{16}) (\d+)\r?$", output, re.M)}

    def state(self, action="status", pcm=b""):
        # At 32 members a single store mutation can take five seconds.
        timeout = 900 if action.startswith(("sets ", "select ")) else 100
        return parse_state(self.transfer(self.command + action, pcm, timeout=timeout))

    def stage(self, alias, pcm, key=None):
        suffix = f" {key}" if key else ""
        data = self.transfer(f"{self.command}stage {alias} {len(pcm)}{suffix}", pcm, timeout=200 if key else 100)
        if "PROFILE SAVED" in data:
            return True
        if "PROFILE REUSED" in data:
            return False
        raise RuntimeError("未确认声纹注册结果已加密保存")

    def idle(self, *, connected=False):
        from echo_eval.runner.dialogue_voice import dialogue_component
        pid = self.adb.shell("pidof " + PACKAGE, check=False, timeout=5).stdout.strip()
        if not pid.isdecimal():
            return False
        result = self.adb.shell(f"am instrument -w --no-restart -e adbVoice probe -e expectedPid {pid} "
                                + dialogue_component(self.adb), check=False, timeout=12)
        f = receipt_fields(result.stdout)
        required = dict(pid=pid, outcome="PROBED", backgroundEnabled="true", runtimeAvailable="true",
                        listening="true", activeMedia="false")
        if connected:
            required["connected"] = "true"
        return result.returncode == 0 and all(f.get(k) == v for k, v in required.items())

    def identity(self):
        serial = self.adb.shell("getprop ro.serialno", timeout=6).stdout.strip()
        if not serial:
            raise RuntimeError("无法确认设备序列号")
        return hashlib.sha256(serial.encode()).hexdigest()

    def locale(self):
        return self.adb.shell("getprop persist.sys.locale", timeout=5).stdout.strip()

    def check_site(self, language):
        if not language:
            return None
        from echo_eval.runner.dialogue_voice import dialogue_component
        egypt = dialogue_component(self.adb).endswith(".EgyptUiInstrumentation")
        version = self.adb.shell("dumpsys package " + PACKAGE + " | grep versionName=", timeout=10).stdout
        if not version.strip() or egypt != version.strip().endswith("-egypt") or egypt != (language in EGYPT_LOCALES):
            raise RuntimeError("声纹批次语言与主包或测试包的站点不一致，未注册")
        if not egypt:
            return None
        current = self.locale()
        if current not in EGYPT_LOCALES.values():
            raise RuntimeError("埃及版需先设置英语或埃及阿语，未修改系统语言")
        return current

    def set_locale(self, value):
        if value not in EGYPT_LOCALES.values():
            raise ValueError("无效的 S50 测试语言")
        if self.locale() == value:
            return
        # This command uses the test device shell, independently of the assistant UID.
        path = "/data/local/tmp/" + self.name.split("/")[-1]
        try:
            dex = DEX.read_bytes()
            self.transfer(f"sh -c 'set -C; cat > {path} && chmod 400 {path}'", dex)
            checksum = self.adb.shell(f"sha256sum {path}", timeout=8).stdout
            if not checksum.startswith(hashlib.sha256(dex).hexdigest() + " "):
                raise RuntimeError("语言切换工具传输校验失败")
            self.transfer(f"env CLASSPATH={path} app_process /system/bin {HELPER}Locale {value}")
            for _ in range(10):
                time.sleep(1)
                if self.locale() == value and self.idle():
                    return
            raise RuntimeError("语言切换未生效或语音助手未就绪")
        finally:
            self.adb.shell(f"unlink {path}", check=False, timeout=8)

    def restart(self):
        self.adb.shell("am force-stop --user 0 " + PACKAGE, timeout=10)
        # Android 12 can report a late AppOps error after accepting the service start.
        try:
            self.transfer(self.command + "start")
        except RuntimeError:
            pass
        from echo_eval.runner.dialogue_voice import dialogue_component
        egypt = dialogue_component(self.adb).endswith(".EgyptUiInstrumentation")
        if egypt:
            # Egypt starts the microphone before the desktop is attached and WSS connects.
            self.adb.shell("am broadcast -a com.huawei.action.LANUCHER_SHOW -p " + PACKAGE, timeout=12)
        for _ in range(15):
            time.sleep(1.5)
            if self.idle(connected=True):
                return
        raise RuntimeError("切换声纹后语音助手未恢复连接和待唤醒状态")


def set_key(aliases):
    # Reuse one encrypted archive for a cohort, independent of case order.
    digest = hashlib.sha256(",".join(sorted(aliases)).encode("ascii")).hexdigest()
    return "Set" + digest[:32]


def select(device, aliases, enabled, *, archives=(), activate=False):
    if any(not re.fullmatch(r"Echo[0-9a-f]{16}", alias) for alias in aliases):
        raise ValueError("声纹测试成员标记无效")
    if any(not re.fullmatch(r"Set[0-9a-f]{32}", key) for key in archives):
        raise ValueError("声纹测试库标记无效")
    scope = "sets " + ",".join(archives) + " " if archives else ""
    command = "activate" if activate else "select"
    device.state(scope + " ".join([command, "on" if enabled else "off", *aliases]))
    saved = device.state(scope + "verify")
    expected = State(enabled, len(aliases), len(aliases) if enabled else 0, tuple(aliases))
    if saved != expected:
        raise RuntimeError("声纹成员、开关或开话参数复核失败")
    device.restart()


def restore(device, original):
    if original["identity"] != device.identity():
        raise RuntimeError("设备与开测前不一致，未修改声纹开关")
    try:
        if original.get("locale"):
            device.set_locale(original["locale"])
    finally:
        # A failed locale change must not leave the test group enabled.
        if original.get("members_changed", True):
            if original["identity"] != device.identity():
                raise RuntimeError("恢复声纹前设备已变化，未修改新设备")
            select(device, original["aliases"], original["enabled"], archives=original.get("archives", ()))


@contextmanager
def prepare(adb, cases, directory, report, marker=None, *, groups=None, strategy="auto", on_plan=None):
    language = batch_language(cases)
    profiles = samples(cases, directory)
    progress.set_batch_phase(phase="device_running", phase_label="检查 S50 声纹并注册测试说话人")
    with S50(adb).installed() as device:
        if not device.idle():
            raise RuntimeError("S50 未处于待唤醒状态，未注册声纹")
        original_locale = device.check_site(language) if language else None
        target_locale = EGYPT_LOCALES.get(language)
        switch_locale = original_locale != target_locale
        capacity = device.capacity() if strategy == "auto" and groups is None else 3
        groups = groups or plan_groups(cases, strategy, capacity=capacity)
        report.update(archive_sizes=[len(group) for group in groups], capacity=capacity)
        archives = {}
        if capacity == 32:
            for group in groups:
                key = set_key(profiles[name][0] for name in group)
                archives.update(dict.fromkeys(group, key))
        initial = device.state()
        if initial.members != len(initial.aliases):
            raise RuntimeError("S50 含其他成员，已停止，未修改本机声纹")
        device.state("verify")
        report.update(speakers=len(profiles), reused=0, registered=0, groups=0, enabled_before=initial.enabled)
        report["language"] = language
        current = current_key = None
        identity = device.identity()
        original = dict(identity=identity, aliases=initial.aliases, enabled=initial.enabled,
                        locale=original_locale if switch_locale else None, members_changed=False)

        def remember(*, members):
            if marker is not None:
                write_json(marker, dict(original, members_changed=members))
            original["members_changed"] = members

        def activate(case):
            nonlocal current, current_key
            name = speaker(case)
            aliases = active_sets[name]
            if current == aliases:
                return False
            report["switch_pending"] = True
            if not device.idle() or device.identity() != identity:
                raise RuntimeError("S50 忙碌或设备已变化，未切换测试成员")
            if archives:
                # A killed worker can leave members from either side of a switch.
                original["archives"] = ([current_key] if current_key and current_key != archives[name] else []) + [archives[name]]
            remember(members=True)
            select(device, aliases, True, archives=original.get("archives", ()), activate=capacity == 32)
            report.pop("switch_pending")
            current, current_key = aliases, archives.get(name)
            report["groups"] += 1
            print(f"声纹组 {report['groups']}/{len(groups)} 已确认，开话携带 {len(aliases)} 位成员", flush=True)
            return True

        try:
            report["registration_pending"] = True
            if switch_locale:
                remember(members=False)
                device.set_locale(target_locale)
            for name, (alias, pcm) in profiles.items():
                progress.wait_if_paused()
                if archives:
                    added = device.stage(alias, pcm, archives[name])
                else:
                    added = device.stage(alias, pcm)
                report["registered" if added else "reused"] += 1
            if archives:
                sizes = {}
                for group in groups:
                    measured = device.sizes(archives[group[0]])
                    sizes.update({name: measured.get(profiles[name][0], 0) for name in group})
                groups, report["binding_bytes"] = binding_groups(groups, sizes)
            report["group_sizes"] = [len(group) for group in groups]
            active_sets = {name: tuple(profiles[m][0] for m in group) for group in groups for name in group}
            if on_plan:
                on_plan(groups)
            print(f"S50 声纹准备完成，共 {len(profiles)} 位，本次新增 {report['registered']} 位", flush=True)
            report.pop("registration_pending")
            yield activate
        finally:
            if original["members_changed"] or switch_locale:
                report["restored"] = False
                restore(device, original)
                if marker is not None:
                    marker.unlink(missing_ok=True)
            report["restored"] = True


def restore_interrupted(adb, marker):
    """A Windows taskkill does not unwind the worker's context managers."""
    original = json.loads(marker.read_bytes())
    with S50(adb).installed() as device:
        restore(device, original)
    marker.unlink()
