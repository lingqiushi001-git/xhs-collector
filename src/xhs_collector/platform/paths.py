import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

PROFILE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,47}$"
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)),
}


def valid_profile(value):
    return (
        isinstance(value, str) and re.fullmatch(PROFILE_PATTERN, value) is not None
        and value not in _WINDOWS_RESERVED
    )


def private_home(env=None, platform=None, home=None):
    env = os.environ if env is None else env
    if env.get("XHS_HOME"):
        return Path(env["XHS_HOME"]).expanduser()
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        appdata = env.get("LOCALAPPDATA") or env.get("APPDATA")
        if appdata:
            return Path(appdata) / "xhs-collector"
        base = Path.home() if home is None else Path(home)
        return base / "AppData" / "Local" / "xhs-collector"
    base = Path.home() if home is None else Path(home)
    if platform == "darwin":
        return base / "Library" / "Application Support" / "xhs-collector"
    return base / ".xhs-collector"


def canonical_path(path):
    resolved = path.resolve()
    if sys.platform in ("win32", "darwin"):
        folded = os.path.normcase(str(resolved)).casefold()
        if sys.platform == "darwin":
            folded = unicodedata.normalize("NFC", folded)
        return Path(folded)
    return resolved


@dataclass(frozen=True)
class PrivatePaths:
    home: Path
    profile: str

    def __post_init__(self):
        if not valid_profile(self.profile):
            raise ValueError("invalid profile")

    @property
    def root(self):
        return self.home / "profiles" / self.profile

    @property
    def config(self):
        return self.root / "config.yaml"

    @property
    def browser(self):
        return self.root / "browser"

    @property
    def db(self):
        return self.root / "state.db"

    @property
    def locks(self):
        return self.home / "locks"

    @property
    def owners(self):
        return self.home / "owners"

    @property
    def snapshots(self):
        return self.root / "snapshots"
