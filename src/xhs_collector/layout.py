import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .platform.paths import _WINDOWS_RESERVED


def relative_path(value):
    if (
        not isinstance(value, str) or not value
        or re.search(r'[\\<>:"|?*\x00-\x1f]', value)
    ):
        raise ValueError("layout paths must be portable and relative")
    parts = value.split("/")
    if any(
        not part or part in (".", "..") or part.endswith((".", " "))
        or part.split(".")[0].casefold() in _WINDOWS_RESERVED
        for part in parts
    ):
        raise ValueError("invalid layout path")
    return PurePosixPath(value)


@dataclass(frozen=True)
class Layout:
    root: Path
    video_dir: str = "videos"
    image_dir: str = "images"
    ledger_md: str = "ledger.md"
    ledger_xlsx: str = "ledger.xlsx"

    def __post_init__(self):
        paths = [relative_path(value) for value in self.entries]
        if paths[2].suffix.lower() != ".md" or paths[3].suffix.lower() != ".xlsx":
            raise ValueError("invalid ledger extension")
        normalized = [PurePosixPath(str(path).casefold()) for path in paths]
        normalized.append(PurePosixPath("assets"))
        for index, path in enumerate(normalized):
            for other in normalized[index + 1:]:
                if path == other or path in other.parents or other in path.parents:
                    raise ValueError("layout targets overlap")

    @property
    def entries(self):
        return self.video_dir, self.image_dir, self.ledger_md, self.ledger_xlsx

    @classmethod
    def from_config(cls, root, value):
        if value["preset"] == "standard":
            layout = cls(root)
            if any(
                value.get(key, getattr(layout, key)) != getattr(layout, key)
                for key in ("video_dir", "image_dir", "ledger_md", "ledger_xlsx")
            ):
                raise ValueError("custom paths require the custom layout preset")
            return layout
        return cls(root, **{key: item for key, item in value.items() if key != "preset"})

    def target(self, value):
        path = self.root.joinpath(*relative_path(value).parts)
        if not path.parent.resolve().is_relative_to(self.root.resolve()):
            raise ValueError("layout path leaves output directory")
        return path
