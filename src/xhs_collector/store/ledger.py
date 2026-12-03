import html
import io
import re
import zipfile
from xml.etree import ElementTree as ET
from urllib.parse import unquote

from ..core.quality_gate import note_id_from_url, note_url, private_url_value, without_private_value
from ..layout import relative_path
from ..platform.secrets import redact

HEADINGS = ("序号", "标题", "链接", "作者", "收藏时间", "类型", "文档路径")
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_LINK = re.compile(r"^\[[^\]]*\]\(<?([^>]+?)>?\)$")


def _link_value(text):
    match = _LINK.fullmatch(text)
    return match[1] if match else text.strip("<>`")


def parse_markdown(text):
    """Read the seven-column ledger, including links from earlier releases."""
    entries = {}
    seen_heading = False
    for line in (text or "").splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [html.unescape(cell.strip().replace(r"\|", "|"))
                 for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if tuple(cells) == HEADINGS:
            seen_heading = True
            continue
        if not seen_heading:
            continue
        if len(cells) != 7:
            raise ValueError("invalid ledger column count")
        if re.fullmatch(r":?-+:?", cells[0]):
            continue
        _, title, link, author, collected, kind, document = cells
        url = _link_value(link)
        note_id = note_id_from_url(url)
        if not note_id or kind not in ("视频", "图文", "video", "image"):
            raise ValueError("invalid ledger row")
        raw_path = _link_value(document)
        if raw_path != document:
            raw_path = unquote(raw_path)
        raw_path = raw_path.replace("\\", "/")
        if raw_path.startswith("./"):
            raw_path = raw_path[2:]
        path = ""
        if raw_path and raw_path != "SKIPPED":
            try:
                path = relative_path(raw_path).as_posix()
            except ValueError:
                pass
        if note_id in entries:
            raise ValueError("duplicate ledger note")
        private = private_url_value(url)
        entries[note_id] = {
            "note_id": note_id, "note_type": "video" if kind in ("视频", "video") else "image",
            "title": redact(without_private_value(title, private)),
            "author": redact(without_private_value(author, private)),
            "collected_at": redact(without_private_value(collected, private)),
            "document_path": path or None, "had_link": bool(document and raw_path != "SKIPPED"),
            "legacy_skipped": raw_path == "SKIPPED", "source_url": url,
        }
    if text and text.strip() and not seen_heading:
        raise ValueError("ledger heading missing")
    return entries


def rows(notes):
    yield HEADINGS
    for index, note in enumerate(notes, start=1):
        note_id = note["note_id"]
        private = note["xsec_token"] if "xsec_token" in note.keys() else ""
        path = note["document_path"]
        if path:
            path = str(relative_path(path))
            if redact(path) != path:
                path = ""
        yield (
            str(index), redact(without_private_value(note["title"], private)), note_url(note_id),
            redact(without_private_value(note["author"] or "", private)), redact(note["collected_at"]),
            "视频" if note["note_type"] == "video" else "图文",
            "SKIPPED" if "quality_status" in note.keys()
            and note["quality_status"] == "confirmed_unavailable" else (path or ""),
        )


def render_markdown(table, *, sync_time="", latest_id="", latest_time=""):
    def cell(value):
        return html.escape(" ".join(value.splitlines()), quote=False).replace("|", "&#124;")

    def line(row):
        return "| " + " | ".join(cell(item) for item in row) + " |"

    header, *body = table
    return "\n".join((
        "# 小红书收藏记录", "",
        f"> 累计收藏数：{len(body)}",
        f"> 上次同步定位：最新一条标识 = `{latest_id}`，收藏时间 = `{latest_time}`，同步时间 = `{sync_time}`",
        "", line(header), line(["---"] * len(header)), *(line(row) for row in body), "",
    )).encode("utf-8")


def render_xlsx(table):
    sheet = ET.Element("worksheet", xmlns=_SHEET_NS)
    data = ET.SubElement(sheet, "sheetData")
    for index, values in enumerate(table, 1):
        row = ET.SubElement(data, "row", r=str(index))
        for column, value in zip("ABCDEFG", values):
            cell = ET.SubElement(row, "c", r=f"{column}{index}", t="inlineStr")
            text = ET.SubElement(ET.SubElement(cell, "is"), "t", {
                "{http://www.w3.org/XML/1998/namespace}space": "preserve",
            })
            value = re.sub(r"_x[0-9a-fA-F]{4}_", lambda match: "_x005F_" + match[0][1:], value)
            text.text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", value)
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>'
        ),
        "_rels/.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_REL_NS}/officeDocument" Target="xl/workbook.xml"/></Relationships>'
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_REL_NS}"><sheets>'
            '<sheet name="收藏台账" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
        ),
        "xl/worksheets/sheet1.xml": ET.tostring(sheet, encoding="utf-8", xml_declaration=True),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            entry = zipfile.ZipInfo(name)
            archive.writestr(entry, content, compress_type=zipfile.ZIP_DEFLATED)
    return buffer.getvalue()
