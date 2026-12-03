import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from ..contract import Code, CollectorError

CHANNELS = {
    "edge": ("msedge.exe", ("Microsoft", "Edge", "Application"), "Microsoft Edge"),
    "chrome": ("chrome.exe", ("Google", "Chrome", "Application"), "Google Chrome"),
    "chromium": ("chromium.exe", ("Chromium", "Application"), "Chromium"),
}


def registry_paths(executable):
    import winreg

    key_name = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{executable}"
    flags = {winreg.KEY_READ, winreg.KEY_READ | winreg.KEY_WOW64_32KEY,
             winreg.KEY_READ | winreg.KEY_WOW64_64KEY}
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for flag in sorted(flags):
            try:
                with winreg.OpenKey(hive, key_name, 0, flag) as key:
                    value, kind = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                yield Path(os.path.expandvars(value.strip('"')))


def _candidates(channel, platform, env, home, registry):
    executable, subdir, bundle = CHANNELS[channel]
    if platform == "win32":
        windows_executables = (executable, "chrome.exe") if channel == "chromium" else (executable,)
        for name in windows_executables:
            if channel != "chromium" or name == executable:
                yield from registry(name)
            for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
                if env.get(key):
                    yield Path(env[key]).joinpath(*subdir, name)
    elif platform == "darwin":
        app = Path(f"{bundle}.app") / "Contents" / "MacOS" / bundle
        if home is None:
            try:
                home = Path.home()
            except RuntimeError:
                pass
        if home is not None:
            yield Path(home) / "Applications" / app
        yield Path("/Applications") / app


def detect_browser(config, *, platform=None, env=None, home=None, registry=None, usable=None):
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    registry = registry_paths if registry is None else registry
    if usable is None:
        usable = lambda path: path.is_file() and (platform == "win32" or os.access(path, os.X_OK))
    if config["executable"]:
        path = Path(config["executable"]).expanduser()
        return path.resolve() if usable(path) else None
    channels = CHANNELS if config["channel"] == "auto" else (config["channel"],)
    for channel in channels:
        for path in _candidates(channel, platform, env, home, registry):
            if usable(path):
                return path
    return None


@contextmanager
def launch_browser(config, directory, *, visible=False):
    executable = detect_browser(config)
    if executable is None:
        raise CollectorError(Code.BROWSER_UNAVAILABLE, "BROWSER_NOT_FOUND")
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / "DevToolsActivePort"
    marker.unlink(missing_ok=True)
    command = [
        str(executable), f"--user-data-dir={directory}", "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
        "--new-window",
    ]
    if config["headless"] and not visible:
        command.append("--headless=new")
    try:
        process = subprocess.Popen(
            [*command, "about:blank"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise CollectorError(Code.BROWSER_UNAVAILABLE, "BROWSER_LAUNCH_FAILED") from None
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            try:
                parts = marker.read_text(encoding="ascii").splitlines()
                port = int(parts[0])
                if 0 < port < 65536 and parts[1].startswith("/devtools/browser/"):
                    yield port
                    return
            except (FileNotFoundError, IndexError, ValueError):
                pass
            time.sleep(0.1)
        raise CollectorError(Code.BROWSER_UNAVAILABLE, "CDP_PORT_UNAVAILABLE")
    finally:
        if process.poll() is None:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
