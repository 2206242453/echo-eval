"""Native Windows window for configuring and running a site Agent."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .desktop_runtime import AgentController
from .desktop_settings import DesktopSettings, load_desktop_settings, save_desktop_settings


class AgentDesktop:
    def __init__(self, window: tk.Tk, root: Path) -> None:
        self.window = window
        self.root = root
        self.controller = AgentController(root)
        self.stopping = False
        self.closing = False
        self.was_running = False
        self.log_version: tuple[Path, int, int] | None = None

        load_error = ""
        try:
            settings = load_desktop_settings(root)
        except (OSError, ValueError) as error:
            settings = DesktopSettings()
            load_error = f"读取配置失败，重新填写后可保存。{error}"

        self.fields = {
            key: tk.StringVar(window, value=str(getattr(settings, key)))
            for key in (
                "cloud_address", "agent_id", "token", "ca_file", "device_host", "device_port",
                "adb_path", "ffmpeg_path", "scrcpy_path", "dialogue_reply_quiet_sec",
            )
        }
        self.video_enabled = tk.BooleanVar(window, value=settings.dialogue_case_video)
        self.show_settings = tk.BooleanVar(window, value=not all((settings.cloud_address, settings.agent_id, settings.token)))
        self.summary = tk.StringVar(window, value="Agent 未启动")
        self.detail = tk.StringVar(window, value=load_error)
        self.editors: list[ttk.Entry | ttk.Button | ttk.Checkbutton] = []

        window.title("Echo Eval 现场 Agent")
        window.geometry("650x670" if self.show_settings.get() else "650x480")
        window.minsize(580, 480)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(0, weight=1)
        window.protocol("WM_DELETE_WINDOW", self.close)

        panel = ttk.Frame(window, padding=16)
        panel.grid(sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(6, weight=1)

        cloud = self.cloud = ttk.LabelFrame(panel, text="云端连接", padding=(12, 7))
        cloud.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        cloud.columnconfigure(1, weight=1)
        self._entry(cloud, "cloud_address", "云端地址", 0)
        self._entry(cloud, "agent_id", "Agent ID", 1)
        self._entry(cloud, "token", "令牌", 2, masked=True)
        self._entry(cloud, "ca_file", "根证书（可选）", 3, browse=True)
        ttk.Label(cloud, text="例如 wss://服务器IP:8780。仅选择已核对的 PEM 根证书。").grid(
            row=4, column=1, columnspan=2, sticky="w", padx=(8, 0),
        )

        device = ttk.LabelFrame(panel, text="S50 设备连接", padding=(12, 7))
        device.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        device.columnconfigure(1, weight=1)
        self._entry(device, "device_host", "S50 IP", 0)
        self._entry(device, "device_port", "ADB 端口", 1)
        self._entry(device, "dialogue_reply_quiet_sec", "追问静候（秒）", 2)
        video = ttk.Checkbutton(device, text="主对话整条用例录屏（带现场声音）", variable=self.video_enabled)
        video.grid(row=3, column=1, sticky="w")
        self.editors.append(video)

        ttk.Checkbutton(panel, text="云端连接与工具路径", variable=self.show_settings, command=self._toggle_settings).grid(
            row=1, column=0, sticky="w", pady=(0, 6),
        )
        self.tools = ttk.LabelFrame(panel, text="工具路径（留空使用 PATH）", padding=(12, 7))
        self.tools.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        self.tools.columnconfigure(1, weight=1)
        for row, (key, label) in enumerate((("adb_path", "ADB"), ("ffmpeg_path", "FFmpeg"), ("scrcpy_path", "scrcpy"))):
            self._entry(self.tools, key, label, row, browse=True)
        self._toggle_settings()

        actions = ttk.Frame(panel)
        actions.grid(row=4, column=0, sticky="ew", pady=(2, 8))
        self.start_button = ttk.Button(actions, text="保存并启动 Agent", command=self.start)
        self.start_button.pack(side="left", padx=(0, 8))
        self.stop_button = ttk.Button(actions, text="停止", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=(0, 8))
        self.save_button = ttk.Button(actions, text="保存配置", command=self.save)
        self.save_button.pack(side="left")

        status = ttk.Frame(panel)
        status.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(status, textvariable=self.summary).pack(anchor="w")
        message = ttk.Label(status, textvariable=self.detail, wraplength=620)
        message.pack(anchor="w", fill="x", pady=(3, 0))
        status.bind("<Configure>", lambda event: message.configure(wraplength=max(event.width - 4, 1)))

        log = ttk.LabelFrame(panel, text="运行日志", padding=8)
        log.grid(row=6, column=0, sticky="nsew")
        log.columnconfigure(0, weight=1)
        log.rowconfigure(0, weight=1)
        self.log = ScrolledText(log, height=9, width=1, wrap="char", state="disabled", font="TkFixedFont")
        self.log.grid(sticky="nsew")
        window.after(0, self.refresh)

    def _entry(self, box: ttk.LabelFrame, key: str, label: str, row: int, *, masked: bool = False, browse: bool = False) -> None:
        ttk.Label(box, text=label, width=11).grid(row=row, column=0, sticky="w", pady=3)
        entry = ttk.Entry(box, textvariable=self.fields[key], show="*" if masked else "")
        entry.grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=3)
        self.editors.append(entry)
        if browse:
            button = ttk.Button(box, text="浏览…", command=lambda: self._browse(key))
            button.grid(row=row, column=2, padx=(8, 0))
            self.editors.append(button)

    def _browse(self, key: str) -> None:
        certificate = key == "ca_file"
        filename = filedialog.askopenfilename(
            parent=self.window,
            title="选择可信的 PEM 根证书" if certificate else "选择可执行文件",
            filetypes=(("PEM 根证书", "*.crt *.pem *.cer") if certificate else ("可执行文件", "*.exe"),
                       ("所有文件", "*.*")),
        )
        if filename:
            self.fields[key].set(filename)

    def _toggle_settings(self) -> None:
        expanded = self.show_settings.get()
        for group in (self.cloud, self.tools):
            if expanded:
                group.grid()
            else:
                group.grid_remove()
        self.window.minsize(580, 650 if expanded else 440)

    def _read_inputs(self) -> DesktopSettings:
        values = {key: field.get() for key, field in self.fields.items() if key != "device_port"}
        raw_port = self.fields["device_port"].get().strip()
        if not (raw_port.isascii() and raw_port.isdecimal() and 1 <= len(raw_port) <= 5):
            raise ValueError("ADB 端口请输入 1 到 65535 的整数。")
        quiet = values.pop("dialogue_reply_quiet_sec").strip()
        if not quiet.isascii() or not quiet.isdecimal() or int(quiet) < 1:
            raise ValueError("主对话追问等待秒数必须是正整数")
        return DesktopSettings(device_port=int(raw_port), dialogue_reply_quiet_sec=int(quiet),
                               dialogue_case_video=self.video_enabled.get(), **values)

    def save(self) -> None:
        if self.controller.running:
            return
        try:
            settings = save_desktop_settings(self.root, self._read_inputs())
        except (OSError, ValueError) as error:
            messagebox.showerror("无法保存配置", str(error), parent=self.window)
            return
        for key, field in self.fields.items():
            field.set(str(getattr(settings, key)))
        self.detail.set("配置已保存。")

    def start(self) -> None:
        if self.controller.running:
            return
        try:
            self.controller.start(self._read_inputs())
        except (OSError, RuntimeError, ValueError) as error:
            self._read_log()
            messagebox.showerror("无法启动 Agent", str(error), parent=self.window)
            return
        self.was_running = True
        self.summary.set("Agent 正在启动")
        self.detail.set("")
        self._set_controls(running=True)
        self._read_log()

    def stop(self) -> None:
        if not self.controller.running or self.stopping:
            return
        try:
            self.controller.stop()
        except (OSError, RuntimeError, ValueError) as error:
            self.closing = False
            messagebox.showerror("无法停止 Agent", str(error), parent=self.window)
            return
        self.stopping = True
        self.summary.set("Agent 正在停止")
        self.detail.set("正在等待现场任务和录屏收尾。")
        self._set_controls(running=True)

    def close(self) -> None:
        if not self.controller.running:
            self.window.destroy()
        elif self.stopping or messagebox.askyesno("退出 Agent", "停止 Agent 并在任务收尾后退出？", parent=self.window):
            self.closing = True
            self.stop()

    def _set_controls(self, *, running: bool) -> None:
        state = "disabled" if running else "normal"
        for editor in self.editors:
            editor.configure(state=state)
        self.start_button.configure(state=state)
        self.save_button.configure(state=state)
        self.stop_button.configure(state="normal" if running and not self.stopping else "disabled")

    def refresh(self) -> None:
        running = self.controller.running
        if self.closing and not running:
            self.window.destroy()
            return
        if running and not self.stopping:
            status = self.controller.status()
            phase = {"starting": "正在启动", "connecting": "正在连接", "error": "运行异常"}.get(status.get("phase"), "运行中")
            cloud = status.get("cloud_connected")
            device = status.get("device_ok")
            connection = {True: "已连接", False: "未连接", None: "等待状态"}
            self.summary.set(f"Agent {phase}  ·  云端 {connection.get(cloud, '等待状态')}  ·  S50 {connection.get(device, '等待状态')}")
            self.detail.set(status.get("message") or "")
        elif not running and self.was_running:
            exit_code = self.controller.exit_code
            self.summary.set("Agent 已停止" if exit_code in (None, 0) else f"Agent 已退出（退出码 {exit_code}）")
            self.detail.set(self.controller.status().get("message") or "")
            self.stopping = False
            self._set_controls(running=False)
        self.was_running = running
        self._read_log()
        self.window.after(500, self.refresh)

    def _read_log(self) -> None:
        log_path = self.controller.log_path
        if log_path is None:
            return
        try:
            info = log_path.stat()
            version = (log_path, info.st_mtime_ns, info.st_size)
            if version == self.log_version:
                return
            offset = max(0, info.st_size - 65_536)
            with log_path.open("rb") as stream:
                stream.seek(offset)
                tail = stream.read(65_536)
        except OSError:
            return
        new_session = self.log_version is None or self.log_version[0] != log_path
        self.log_version = version
        if offset and b"\n" in tail:
            tail = tail.partition(b"\n")[2]
        top, bottom = self.log.yview()
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.insert("end", tail.decode("utf-8", errors="replace").replace("\r\n", "\n"))
        self.log.configure(state="disabled")
        if new_session or bottom >= 0.99:
            self.log.see("end")
        else:
            self.log.yview_moveto(top)


def run_desktop(root: Path) -> None:
    window = tk.Tk()
    AgentDesktop(window, root)
    window.mainloop()
