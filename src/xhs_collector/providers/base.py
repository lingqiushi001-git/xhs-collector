from dataclasses import dataclass
from typing import Literal, Mapping, Optional, Protocol

ExtractStatus = Literal["ok", "page_transient", "channel_rate_limited",
                        "needs_review", "confirmed_unavailable"]


@dataclass(frozen=True)
class ExtractResult:
    status: ExtractStatus
    text: str = ""
    reason: str = ""
    empty_like: bool = False
    evidence: str = ""
    permanent: bool = False
    sent: Optional[bool] = None


@dataclass(frozen=True)
class SummaryResult:
    status: Literal["ok", "needs_review", "disabled"]
    text: str = ""
    model: str = ""
    reason: str = ""
    sent: bool = False


class VideoTranscriptProvider(Protocol):
    def extract_video(self, note: Mapping) -> ExtractResult:
        ...


class ImageExtractProvider(Protocol):
    def extract_image(self, note: Mapping) -> ExtractResult:
        ...


class SummaryProvider(Protocol):
    def summarize(self, raw_text: str) -> SummaryResult:
        ...
