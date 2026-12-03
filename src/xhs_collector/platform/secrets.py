import ctypes
import os
import re
import subprocess
import sys

_SENSITIVE = re.compile(
    r'''(?is)\b(?:xsec_token|api[_-]?key|access[_-]?token|password|authorization)\s*[:=]\s*(?:bearer\s+)?[^\s&;]+|\bcookie\s*[:=][^\r\n]*|\b(?:sk-[A-Za-z0-9_-]{10,}|gh[pousr]_[A-Za-z0-9_]{15,}|AIza[A-Za-z0-9_-]{25,}|AKIA[A-Z0-9]{16})|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)'''
)
_LOCAL_PATH = re.compile(r'''(?i)(?:(?<![\w])[A-Z]:[\\/]|~[\\/]|(?<![\w./:-])/(?!/))[^\s<>"']+''')
_WEB_LINK = re.compile(r'https?://[^\s<>"\]]+', re.I)


def _redact_link(match):
    source = match[0]
    # Keep punctuation belonging to the surrounding Markdown or sentence.
    offset = len(source)
    while offset and source[offset - 1] in ".,;，。；！":
        offset -= 1
    while offset and source[offset - 1] == ")" and source[:offset].count(")") > source[:offset].count("("):
        offset -= 1
    link = source[:offset].split("?", 1)[0].split("#", 1)[0]
    return ("[已隐去链接]" if "@" in link else link) + source[offset:]


def redact(text, env=None):
    env = os.environ if env is None else env
    names = {env.get(key, "") for key in ("USER", "USERNAME", "LOGNAME")} - {""}
    text = _WEB_LINK.sub(_redact_link, str(text))
    text = _SENSITIVE.sub("[已隐去]", text)
    text = _LOCAL_PATH.sub("[已隐去路径]", text)
    for name in names:
        text = re.sub(rf"(?<![\w-]){re.escape(name)}(?![\w-])", "[已隐去]", text, flags=re.I)
    return text


def keychain_secret(target):
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", target],
            capture_output=True, text=True, encoding="utf-8", timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    return result.stdout.rstrip("\r\n") or None if result.returncode == 0 else None


def windows_secret(target):
    from ctypes import wintypes

    class Credential(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD), ("type", wintypes.DWORD),
            ("target", wintypes.LPWSTR), ("comment", wintypes.LPWSTR),
            ("written", wintypes.FILETIME), ("size", wintypes.DWORD),
            ("blob", ctypes.POINTER(ctypes.c_ubyte)), ("persist", wintypes.DWORD),
            ("attribute_count", wintypes.DWORD), ("attributes", ctypes.c_void_p),
            ("alias", wintypes.LPWSTR), ("username", wintypes.LPWSTR),
        ]

    api = ctypes.WinDLL("Advapi32", use_last_error=True)
    read = api.CredReadW
    read.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                     ctypes.POINTER(ctypes.POINTER(Credential)))
    read.restype = wintypes.BOOL
    free = api.CredFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = None
    record = ctypes.POINTER(Credential)()
    if not read(target, 1, 0, ctypes.byref(record)):
        return None
    try:
        value = ctypes.string_at(record.contents.blob, record.contents.size)
        return value.decode("utf-16-le").rstrip("\0") or None
    except UnicodeError:
        return None
    finally:
        free(record)


def get_secret(variable, target=None, *, env=None, platform=None):
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if env.get(variable):
        return env[variable]
    if target and platform == "darwin":
        return keychain_secret(target)
    if target and platform == "win32":
        return windows_secret(target)
    return None
