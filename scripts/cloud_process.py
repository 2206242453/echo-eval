"""Stop a previous cloud service only when it belongs to the given checkout."""

from __future__ import annotations

import argparse
import errno
import os
import select
import signal
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import NamedTuple


class ProcessIdentity(NamedTuple):
    service: str
    start_time: int


class Process(NamedTuple):
    pid: int
    identity: ProcessIdentity
    pidfd: int | None


def read_start_time(proc_dir: Path) -> int | None:
    try:
        # The command between parentheses may contain spaces or parentheses.
        fields = (proc_dir / "stat").read_bytes().rsplit(b")", 1)[1].split()
        if fields[0] not in {b"Z", b"X"}:
            return int(fields[19])
    except (OSError, IndexError, ValueError):
        pass
    return None


def command_path(argument: str, cwd: Path) -> Path:
    return (cwd / argument).resolve()


def command_service(root: Path, cwd: Path, executable: Path, args: list[str]) -> str | None:
    if not args or cwd != root / "web":
        return None
    program = executable.name.removesuffix(" (deleted)")
    invoked_as = Path(args[0]).name
    if program in {"node", "nodejs"} and invoked_as in {"node", "nodejs"}:
        options = args[1:]
        script_args = options
        if options and options[0].startswith("--env-file="):
            env_file = options[0].partition("=")[2]
            script_args = options[1:]
        elif len(options) >= 2 and options[0] == "--env-file":
            env_file = options[1]
            script_args = options[2:]
        else:
            env_file = None
        if env_file is not None and command_path(env_file, cwd) != (root / ".env").resolve():
            return None
        if len(script_args) == 1 and command_path(script_args[0], cwd) == (cwd / "cloud-server.mjs").resolve():
            return "web"
    if program == invoked_as == "caddy" and len(args) == 6:
        if args[1:3] == ["run", "--config"] and args[4:] == ["--adapter", "caddyfile"]:
            if command_path(args[3], cwd) in {
                (root / "configs" / name).resolve() for name in ("Caddyfile.public-ip", "Caddyfile.https")
            }:
                return "proxy"
    return None


def environment_matches(service: str, root: Path, environ: bytes) -> bool:
    keys = {b"ECHO_EVAL_ROOT", b"ECHO_EVAL_MODE", b"ECHO_EVAL_CADDY_ADMIN", b"XDG_DATA_HOME"}
    env = {}
    for record in environ.split(b"\0"):
        key, _, value = record.partition(b"=")
        if key in keys:
            env.setdefault(key, value)
    configured_root = env.get(b"ECHO_EVAL_ROOT")
    if configured_root is not None:
        path = Path(os.fsdecode(configured_root))
        if not path.is_absolute() or path.resolve() != root:
            return False
    if service == "web":
        return env.get(b"ECHO_EVAL_MODE", b"cloud") == b"cloud"
    return (
        configured_root is not None
        and env.get(b"ECHO_EVAL_MODE") == b"cloud"
        and env.get(b"ECHO_EVAL_CADDY_ADMIN") == b"off"
        and env.get(b"XDG_DATA_HOME") == os.fsencode(root / ".runtime" / "caddy-data")
    )


def identify(root: Path, proc_dir: Path) -> ProcessIdentity | None:
    start_time = read_start_time(proc_dir)
    if start_time is None:
        return None
    try:
        cwd = (proc_dir / "cwd").readlink()
        if cwd != root / "web":
            return None
        executable = (proc_dir / "exe").readlink()
        args = [os.fsdecode(argument) for argument in (proc_dir / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
        service = command_service(root, cwd, executable, args)
        if service and environment_matches(service, root, (proc_dir / "environ").read_bytes()):
            if start_time == read_start_time(proc_dir):
                return ProcessIdentity(service, start_time)
    except (OSError, RuntimeError):
        pass
    return None


def open_pidfd(pid: int) -> int | None:
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return None
    try:
        return os.pidfd_open(pid)
    except OSError as error:
        if error.errno in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM}:
            return None
        raise


def send_if_owned(root: Path, proc: Path, process: Process, sig: int) -> None:
    if identify(root, proc / str(process.pid)) != process.identity:
        return
    try:
        if process.pidfd is not None:
            signal.pidfd_send_signal(process.pidfd, sig)
        elif sig == signal.SIGTERM:
            # With no pidfd, check ownership immediately before the graceful signal.
            os.kill(process.pid, sig)
    except ProcessLookupError:
        pass


def still_running(proc: Path, process: Process) -> bool:
    if process.pidfd is None:
        return read_start_time(proc / str(process.pid)) == process.identity.start_time
    poller = select.poll()
    poller.register(process.pidfd, select.POLLIN)
    return not poller.poll(0)


def wait_for_exit(proc: Path, processes: list[Process], timeout: float) -> list[Process]:
    deadline = time.monotonic() + timeout
    while processes:
        processes = [process for process in processes if still_running(proc, process)]
        remaining = deadline - time.monotonic()
        if not processes or remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    return processes


def stop(root: Path, proc: Path = Path("/proc")) -> None:
    with ExitStack() as descriptors:
        processes = []
        for proc_dir in proc.iterdir():
            if not proc_dir.name.isdecimal():
                continue
            identity = identify(root, proc_dir)
            if identity is None:
                continue
            pid = int(proc_dir.name)
            try:
                pidfd = open_pidfd(pid)
            except ProcessLookupError:
                continue
            if pidfd is not None:
                descriptors.callback(os.close, pidfd)
            if identify(root, proc_dir) == identity:
                processes.append(Process(pid, identity, pidfd))
        if not processes:
            return
        print("Stopping the previous Echo Eval cloud instance...", flush=True)
        for process in processes:
            send_if_owned(root, proc, process, signal.SIGTERM)
        remaining = wait_for_exit(proc, processes, 6.0)
        for process in remaining:
            if process.pidfd is not None:
                send_if_owned(root, proc, process, signal.SIGKILL)
        if wait_for_exit(proc, remaining, 2.0):
            raise RuntimeError("The previous cloud instance is still running. Stop it in its original terminal, then retry.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("action", choices=["stop"])
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Linux process inspection is required.")
    try:
        stop(args.root.resolve(strict=True))
    except (OSError, RuntimeError) as error:
        print(f"Unable to stop the previous Echo Eval cloud instance: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
