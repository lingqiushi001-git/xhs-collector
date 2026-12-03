import stat
import sys

WINDOWS_PLACEHOLDER_FLAGS = 0x1000 | 0x40000 | 0x400000
MACOS_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)


def is_placeholder(path, platform=None, stat_file=None, exists=None):
    platform = sys.platform if platform is None else platform
    stat_file = (lambda item: item.lstat()) if stat_file is None else stat_file
    exists = (lambda item: item.is_file()) if exists is None else exists
    try:
        info = stat_file(path)
    except FileNotFoundError:
        return platform == "darwin" and exists(path.with_name(f".{path.name}.icloud"))
    if platform == "win32":
        return bool(getattr(info, "st_file_attributes", 0) & WINDOWS_PLACEHOLDER_FLAGS)
    if platform == "darwin":
        return bool(getattr(info, "st_flags", 0) & MACOS_DATALESS) or path.suffix == ".icloud"
    return False
