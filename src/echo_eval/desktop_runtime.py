"""Launch and stop the desktop application's own Agent process."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from echo_eval.cloud_transport import CA_FILE_ENV
from echo_eval.desktop_session import RUNTIME_ROOT_ENV, SESSION_ENV
from echo_eval.desktop_settings import DesktopSettings, desktop_device_config, save_desktop_settings


class AgentController:
    def __init__(self, root: Path):
        self.root = root
        self.work = root / "artifacts" / "agent"
        self.session: Path | None = None
        self._process: subprocess.Popen | None = None

    @property
    def log_path(self) -> Path | None:
        return self.session / "desktop.log" if self.session is not None else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def exit_code(self) -> int | None:
        return self._process.poll() if self._process is not None else None

    def start(self, settings: DesktopSettings) -> None:
        if self.running:
            raise RuntimeError("现场 Agent 已运行。")
        settings = save_desktop_settings(self.root, settings)
        config_path = desktop_device_config(self.root)
        session = self.work / "desktop" / uuid4().hex
        session.mkdir(parents=True)
        self.session = session
        log_path = session / "desktop.log"
        env = {
            **os.environ,
            RUNTIME_ROOT_ENV: str(self.root),
            SESSION_ENV: str(self.session),
            "ECHO_EVAL_AGENT_ID": settings.agent_id,
            "ECHO_EVAL_AGENT_TOKEN": settings.token,
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
        }
        if settings.ca_file:
            env[CA_FILE_ENV] = settings.ca_file
        launch_args = [
            "--cloud", settings.cloud_address, "--config", str(config_path),
            "--work", str(self.work),
        ]
        with log_path.open("a", encoding="utf-8", buffering=1) as log:
            log.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 启动 {settings.agent_id} → {settings.cloud_address}\n")
            if getattr(sys, "frozen", False):
                argv = [sys.executable, "--internal-agent", str(log_path), *launch_args]
            else:
                python = Path(sys.executable)
                if python.name.lower() == "pythonw.exe":
                    python = python.with_name("python.exe")
                env["PYTHONPATH"] = str(self.root / "src")
                argv = [str(python), "-B", "-m", "echo_eval.cloud_agent", *launch_args]
            self._process = subprocess.Popen(
                argv,
                cwd=self.root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )

    def stop(self) -> None:
        if self.running and self.session is not None:
            (self.session / "stop").touch()

    def status(self) -> dict:
        try:
            if self.session is not None:
                state = json.loads((self.session / "status.json").read_text(encoding="utf-8"))
                if isinstance(state, dict):
                    return state
        except (OSError, ValueError):
            pass
        return {}
