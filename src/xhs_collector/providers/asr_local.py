from .base import ExtractResult


class LocalASRProvider:
    def extract_video(self, note):
        return ExtractResult("page_transient", reason="PROVIDER_NOT_ENABLED_P4")
