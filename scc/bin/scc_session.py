#!/usr/bin/env python3
"""Run the GUI together with a private scc-daemon.

The daemon is started in the foreground as a child process. When this process
or the GUI exits, the daemon is stopped and all virtual input devices disappear.
On Linux the children also get a parent-death signal, so even a SIGKILLed
launcher takes the daemon down with it.
"""
from __future__ import annotations

import ctypes
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time

from scc.paths import get_config_path
from scc.tools import find_binary

PR_SET_PDEATHSIG = 1
DAEMON_START_TIMEOUT = 10.0
DAEMON_STOP_TIMEOUT = 5.0
TERMINATE_TIMEOUT = 5.0


def _set_parent_death_signal(sig: int) -> None:
	if sys.platform != "linux":
		return
	try:
		libc = ctypes.CDLL(None, use_errno=True)
		libc.prctl(PR_SET_PDEATHSIG, sig, 0, 0, 0)
	except Exception:
		pass


def _popen(cmd: list[str], env: dict[str, str]) -> subprocess.Popen:
	preexec_fn = None
	if sys.platform == "linux":
		preexec_fn = lambda: _set_parent_death_signal(signal.SIGTERM)
	return subprocess.Popen(cmd, env=env, preexec_fn=preexec_fn)


def _daemon_ready(socket_path: str, timeout: float = DAEMON_START_TIMEOUT) -> bool:
	"""Return True once scc-daemon accepts connections on its control socket."""
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if os.path.exists(socket_path):
			try:
				with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
					sock.settimeout(0.25)
					sock.connect(socket_path)
					if sock.recv(64):
						return True
			except OSError:
				pass
		time.sleep(0.05)
	return False


def _stop(proc: subprocess.Popen | None, timeout: float = TERMINATE_TIMEOUT) -> None:
	if proc is None or proc.poll() is not None:
		return
	proc.terminate()
	try:
		proc.wait(timeout=timeout)
	except subprocess.TimeoutExpired:
		proc.kill()
		proc.wait()


def _stop_existing_daemon() -> None:
	"""Stop the normal daemon so this exclusive session owns uinput devices."""
	config_path = get_config_path()
	socket_path = os.path.join(config_path, "daemon.socket")
	pid_path = os.path.join(config_path, "daemon.pid")
	if not os.path.exists(socket_path):
		return
	if not os.path.exists(pid_path):
		try:
			os.unlink(socket_path)
		except OSError:
			pass
		return

	# Do not inherit the private socket paths from a parent scc-session.
	env = os.environ.copy()
	env.pop("SCC_DAEMON_SOCKET", None)
	env.pop("SCC_DAEMON_PID_FILE", None)
	subprocess.run([find_binary("scc-daemon"), "stop", "--once"], check=False, env=env, timeout=DAEMON_STOP_TIMEOUT)
	deadline = time.monotonic() + DAEMON_STOP_TIMEOUT
	while os.path.exists(socket_path) and time.monotonic() < deadline:
		time.sleep(0.05)


def _raise_exit(signum, _frame) -> None:
	raise SystemExit(128 + signum)


def main() -> int:
	signal.signal(signal.SIGINT, _raise_exit)
	signal.signal(signal.SIGTERM, _raise_exit)

	# A private socket keeps the GUI bound to the daemon this session owns.
	runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
	temp_dir = runtime_dir if runtime_dir and os.path.isdir(runtime_dir) else None
	with tempfile.TemporaryDirectory(prefix="scc-session-", dir=temp_dir) as session_dir:
		_stop_existing_daemon()
		env = os.environ.copy()
		env["SCC_DAEMON_SOCKET"] = os.path.join(session_dir, "daemon.socket")
		env["SCC_DAEMON_PID_FILE"] = os.path.join(session_dir, "daemon.pid")
		return _run_session(env)


def _run_session(env: dict[str, str]) -> int:
	daemon = None
	gui = None
	try:
		daemon = _popen([find_binary("scc-daemon"), "start", "--foreground"], env)
		if not _daemon_ready(env["SCC_DAEMON_SOCKET"]):
			print("scc-daemon did not start; see its output above.", file=sys.stderr)
			return 1
		gui = _popen([find_binary("sc-controller"), *sys.argv[1:]], env)
		return gui.wait()
	except KeyboardInterrupt:
		return 130
	finally:
		# Stop the GUI before the daemon, otherwise the GUI would try to
		# restart emulation while it is being torn down.
		_stop(gui)
		_stop(daemon)


if __name__ == "__main__":
	sys.exit(main())
