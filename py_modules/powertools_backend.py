import os
import socket
import subprocess
import time

import decky_plugin

BACKEND_PORT = 44443
_backend_proc = None
_stdout_log = None


def _plugin_dir():
    return os.environ.get(
        "DECKY_PLUGIN_DIR",
        f"{decky_plugin.DECKY_USER_HOME}/homebrew/plugins/PowerTDPMerge",
    )


def _bin_dir():
    return os.path.join(_plugin_dir(), "bin")


def _backend_path():
    return os.path.join(_bin_dir(), "backend")


def _port_open():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", BACKEND_PORT)) == 0


def _backend_env():
    env = os.environ.copy()
    bin_dir = _bin_dir()
    current_ld = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{current_ld}:{bin_dir}" if current_ld else bin_dir
    env.setdefault("DECKY_PLUGIN_DIR", _plugin_dir())
    return env


def start_backend():
    global _backend_proc, _stdout_log

    if _backend_proc and _backend_proc.poll() is None:
        return {"state": "running", "pid": _backend_proc.pid, "owned": True}

    if _port_open():
        decky_plugin.logger.info("PowerTools backend already listening on port 44443")
        return {"state": "external", "pid": None, "owned": False}

    backend = _backend_path()
    if not os.path.exists(backend):
        decky_plugin.logger.error(f"PowerTools backend missing at {backend}")
        return {"state": "missing", "pid": None, "owned": False}

    os.chmod(backend, os.stat(backend).st_mode | 0o111)
    log_path = "/tmp/powertdp-merge-powertools-backend.log"
    stdout_path = "/tmp/powertdp-merge-powertools-backend.stdout.log"
    _stdout_log = open(stdout_path, "wb", buffering=0)
    args = [backend, "--log", log_path]
    _backend_proc = subprocess.Popen(
        args,
        cwd=_plugin_dir(),
        env=_backend_env(),
        stdout=_stdout_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    time.sleep(0.5)
    if _backend_proc.poll() is not None:
        decky_plugin.logger.error(
            f"PowerTools backend exited with code {_backend_proc.returncode}; see {stdout_path} and {log_path}"
        )
        return {"state": "exited", "pid": _backend_proc.pid, "owned": True}

    decky_plugin.logger.info(f"PowerTools backend started with pid {_backend_proc.pid}")
    return {"state": "running", "pid": _backend_proc.pid, "owned": True}


def stop_backend():
    global _backend_proc, _stdout_log

    if not _backend_proc:
        return {"state": "not_started", "pid": None, "owned": False}

    pid = _backend_proc.pid
    if _backend_proc.poll() is None:
        _backend_proc.terminate()
        try:
            _backend_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _backend_proc.kill()
            _backend_proc.wait(timeout=2)

    if _stdout_log:
        try:
            _stdout_log.close()
        except Exception:
            pass
        _stdout_log = None

    _backend_proc = None
    decky_plugin.logger.info(f"PowerTools backend stopped pid {pid}")
    return {"state": "stopped", "pid": pid, "owned": True}


def status():
    if _backend_proc and _backend_proc.poll() is None:
        return {"state": "running", "pid": _backend_proc.pid, "owned": True, "portOpen": _port_open()}
    if _port_open():
        return {"state": "external", "pid": None, "owned": False, "portOpen": True}
    return {"state": "stopped", "pid": None, "owned": False, "portOpen": False}
