import json
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, quote_plus, urlsplit

from ..platform.secrets import redact

FIELDS = ("title", "author", "url", "note_id", "kind", "created_at", "collected_at",
          "cover", "status", "ai_model", "generated_at")
NOTE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
SITE = "https://www.xiaohongshu.com"
KINDS = {"video": "视频", "image": "图文"}
RAW_HEADINGS = {"video": "视频逐字稿", "image": "原文内容"}
_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_BUTTON = re.compile(r"^[^\S\n]*(?:复制|复制代码)[^\S\n]*$", re.M)
_BANNER = re.compile(r"^[^\S\n]*>[^\S\n]*⚠️?[^\n]*$", re.M)
_OPENING = re.compile(r"(?:根据你[^\n]{0,45}以下[^\n]{0,35}|以下是(?:你|该|这条|这段)[^\n]{0,40}(?:逐字稿|原文|总结)[：:。！!]?)")
_CLOSING = re.compile(r"希望以上[^\n]{0,40}(?:如有需要|如需|有所帮助)[^\n]{0,35}")
_SUMMARY = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*[ \t]*)?(?:[📌📝📋💡✨🎯🔍]\ufe0f?[ \t]*)?"
    r"(?:\*\*[ \t]*)?(?:(?:[视視][频頻]|内容|核心)[ \t]*)?[总總][结結]"
    r"[ \t]*(?:\*\*)?[ \t]*(?:[：:][ \t]*(?:\*\*)?[ \t]*(?P<inline>\S[^\n]*)?)?[ \t]*$", re.M,
)
_SECTION = re.compile(r"^##[ \t]+(视频逐字稿|原文内容|核心总结)[ \t]*[：:]?[ \t]*$", re.M)
_RAW_LABEL = re.compile(r"\A[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?(?:原文内容|正文原文|笔记原文)"
                        r"(?:\*\*)?[ \t]*[：:]?[ \t]*(?:\*\*)?[ \t]*\n")
_PLACEHOLDER = re.compile(
    r"问题分析中|正在分析|正在思考|思考中|分析中|正在生成|加载中|正在处理|[（(]暂无内容[）)]|"
    r"待你补充要点|待补充[（(]点点未返回总结"
)
_REFUSAL = re.compile(r"无法访问|无法获取|无法打开|已失效|不存在|打不开|暂时无法|访问失败|无法读取视频|看不到视频")
_THINKING = re.compile(r"</?think\b[^>]*>|thinking\s+process\s*[:：]|让我先分析一下|让我先想想|"
                       r"我需要先分析|(?:思考|推理)过程\s*[:：]", re.I)
_TOKEN = re.compile(r"\bxsec_token\s*=", re.I)
_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.M | re.S)
_FIELD = re.compile(r"^([a-z_]+):[ \t]*(.*)$")
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f\ud800-\udfff\ufffe\uffff]')
_RESERVED_NAME = re.compile(r"(?i)^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])(?:\.|$)")


@dataclass(frozen=True)
class Quality:
    status: str
    raw_text: str
    summary: str
    raw_ok: bool
    summary_ok: bool
    empty_like: bool = False


@dataclass(frozen=True)
class Document:
    fields: dict
    raw_text: str
    summary: str
    quality: Quality
    has_legacy_token: bool
    has_zero_width: bool
    has_button: bool
    has_banner: bool
    has_legacy_summary: bool
    false_done: bool
    preamble: str = ""


def note_url(note_id):
    if not NOTE_ID.fullmatch(note_id or ""):
        raise ValueError("invalid note ID")
    return f"{SITE}/explore/{note_id}"


def note_id_from_url(url):
    try:
        parts = urlsplit(url)
        segments = parts.path.strip("/").split("/")
        if (parts.scheme in ("http", "https")
                and parts.netloc.lower() in ("www.xiaohongshu.com", "xiaohongshu.com",
                                            "www.rednote.com", "rednote.com")
                and len(segments) == 2 and segments[0] == "explore"
                and NOTE_ID.fullmatch(segments[1])):
            return segments[1]
    except ValueError:
        pass
    return None


def private_url_value(url):
    try:
        return parse_qs(urlsplit(url).query).get("xsec_token", [""])[0]
    except ValueError:
        return ""


def without_private_value(text, value):
    if value:
        for variant in sorted({value, quote(value, safe=""), quote_plus(value)}, key=len, reverse=True):
            text = text.replace(variant, "[已隐去]")
    return text


def _clean_banners(text):
    lines = text.strip("\n").split("\n")
    # Historical alerts are blockquotes before the first content heading.
    first_heading = next((index for index, line in enumerate(lines) if _SECTION.fullmatch(line)), None)
    if first_heading is None:
        first_heading = next((index for index, line in enumerate(lines)
                              if line.strip() and not _BANNER.fullmatch(line)
                              and not (index == 0 and line.startswith("# "))), len(lines))
    head = _BANNER.sub("", "\n".join(lines[:first_heading]))
    tail = "\n".join(lines[first_heading:])
    return "\n".join(filter(None, (head, tail)))


def clean_text(text):
    text = _ZERO_WIDTH.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n"))
    lines = _BUTTON.sub("", _clean_banners(text)).strip().splitlines()
    if lines and _OPENING.fullmatch(lines[0].strip()):
        lines.pop(0)
    if lines and _CLOSING.fullmatch(lines[-1].strip()):
        lines.pop()
    return "\n".join(lines).strip()


def split_video_output(text):
    text = clean_text(text)
    matches = list(_SUMMARY.finditer(text))
    raw, summary = (text[:matches[0].start()] if matches else text), ""
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = "\n".join(filter(None, (match["inline"], text[match.end():end].strip())))
        if body:
            raw, summary = text[:match.start()], body
    raw = re.sub(r"\A[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?(?:视频逐字稿|逐字稿)"
                 r"(?:\*\*)?[ \t]*[：:]?[ \t]*(?:\*\*)?[ \t]*\n", "", raw)
    return clean_text(raw), clean_text(summary)


def _flags(text):
    return (bool(_PLACEHOLDER.search(text)), bool(_THINKING.search(text)),
            bool(_REFUSAL.search(text if len(text) < 180 else text[:120])))


def _evaluate(raw, summary, minimum):
    raw, summary = clean_text(raw), clean_text(summary)
    raw_flags, summary_flags = _flags(raw), _flags(summary)
    raw_content = re.sub(r"\s|\[已隐去(?:路径|链接)?\]", "", raw)
    summary_content = _SUMMARY.sub(lambda match: match["inline"] or "", summary)
    summary_content = re.sub(r"\[已隐去(?:路径|链接)?\]", "", summary_content)
    raw_ok = len(raw_content) >= minimum and not any(raw_flags)
    summary_ok = any(char.isalnum() for char in summary_content) and not any(summary_flags)
    if any(raw_flags) or any(summary_flags):
        status = "needs_review"
    elif raw_ok and summary_ok:
        status = "done"
    elif raw_ok or (not raw and not summary):
        status = "pending"
    else:
        status = "needs_review"
    return Quality(status, raw, summary, raw_ok, summary_ok, not raw or raw_flags[0])


def evaluate_video(text):
    return _evaluate(*split_video_output(text), 80)


def evaluate_image(raw_text, summary=""):
    return _evaluate(_RAW_LABEL.sub("", clean_text(raw_text)), summary, 30)


def evaluate_sections(kind, raw_text, summary):
    return _evaluate(raw_text, summary, 80) if kind == "video" else evaluate_image(raw_text, summary)


def safe_note_filename(title, kind):
    label = KINDS.get(kind, kind)
    if label not in KINDS.values():
        raise ValueError("invalid note type")
    name = _UNSAFE_FILENAME.sub("_", unicodedata.normalize("NFC", clean_text(redact(title))))
    name = re.sub(r"\s+", " ", name).strip(" .") or "未命名"
    if _RESERVED_NAME.match(name):
        name = "_" + name
    # Bound UTF-8 bytes as well as UTF-16 units, leaving space for collision suffixes and temp files.
    name = name.encode("utf-8")[:165].decode("utf-8", errors="ignore").rstrip(" .")
    return f"【{label}】{name}.md"


def _scalars(header):
    result = {}
    lines = iter(header.splitlines())
    for line in lines:
        match = _FIELD.fullmatch(line)
        if not match:
            continue
        key, value = match.groups()
        value = value.strip()
        if value.startswith('"'):
            try:
                decoded = json.loads(value)
                if isinstance(decoded, str):
                    value = decoded
            except ValueError:
                pass
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        else:
            value = re.split(r"[ \t]+#", value, maxsplit=1)[0].rstrip()
            if value in ("null", "~"):
                value = ""
        result[key] = value
    return result


def parse_markdown_doc(text):
    front = _FRONTMATTER.match(text)
    metadata = _scalars(front[1]) if front else {}
    fields = {key: metadata.get(key, "") for key in FIELDS}
    fields["note_id"] = fields["note_id"] or note_id_from_url(fields["url"]) or ""
    original_body = text[front.end():] if front else text
    body = clean_text(original_body)
    banner_input = _ZERO_WIDTH.sub("", original_body.replace("\r\n", "\n")).strip("\n")
    kind = next((key for key, label in KINDS.items()
                 if fields["kind"] in (key, label)), None)
    headings = list(_SECTION.finditer(body))
    pieces = {}
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
        value = body[heading.end():end].strip()
        if value:
            pieces[heading[1]] = "\n\n".join(filter(None, (pieces.get(heading[1]), value)))
    preamble = body[:headings[0].start()].strip() if headings else ""
    if kind is None:
        kind = "image" if any(heading[1] == "原文内容" for heading in headings) else "video"
    raw = pieces.get(RAW_HEADINGS[kind], pieces.get(RAW_HEADINGS["image" if kind == "video" else "video"], ""))
    summary = pieces.get("核心总结", "")
    if not headings:
        raw = body
    elif summary and not raw and not any(heading[1] in RAW_HEADINGS.values() for heading in headings):
        raw, preamble = preamble, ""
    has_legacy_summary = not summary and bool(_SUMMARY.search(raw))
    if not summary:
        raw, summary = split_video_output(raw)
    quality = evaluate_sections(kind, raw, summary)
    fields["kind"] = KINDS[kind]
    return Document(fields, quality.raw_text, quality.summary, quality, bool(_TOKEN.search(text)),
                    bool(_ZERO_WIDTH.search(text)), bool(_BUTTON.search(text.replace("\r\n", "\n"))),
                    _clean_banners(banner_input) != banner_input, has_legacy_summary,
                    fields["status"] == "done" and quality.status != "done", preamble)


def render_markdown_doc(fields, raw_text="", summary="", *, preamble="", private_values=(),
                        preserve_body_from=None):
    private_values = (*private_values, private_url_value(fields.get("url", "")))

    def public(value):
        value = str(value or "")
        for private in private_values:
            value = without_private_value(value, private)
        return redact(value).replace("\x00", "")

    url = note_url(fields["note_id"])
    if redact(url, env={}) != url:
        raise ValueError("unsafe canonical note URL")
    values = {key: public(fields.get(key)) for key in FIELDS}
    values.update(url=url, note_id=fields["note_id"])
    header = "\n".join(f"{key}: {json.dumps(values[key], ensure_ascii=False)}" for key in FIELDS)
    frontmatter = f"---\n{header}\n---"
    if preserve_body_from is not None:
        match = _FRONTMATTER.match(preserve_body_from)
        if match:
            return frontmatter + "\n" + public(preserve_body_from[match.end():])
    kind = next(key for key, value in KINDS.items() if value == fields["kind"])
    sections = [frontmatter]
    if preamble:
        sections.append(public(clean_text(preamble)))
    sections.extend((f"## {RAW_HEADINGS[kind]}\n\n{public(clean_text(raw_text))}",
                     f"## 核心总结\n\n{public(clean_text(summary))}"))
    return "\n\n".join(section.rstrip() for section in sections) + "\n"
