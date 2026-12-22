"""Server-side lightweight document extractor for Office (.docx, .xlsx, .pptx) and PDF (.pdf).

Follows Tempo's Thin-Client architecture:
- The user's local companion (`tempo-local` / `tempo_local_client.py`) stays ultra-tiny
  (stdlib + websockets only) and simply streams raw file bytes (base64) for binary office docs.
- All document parsing and text/table extraction runs here on the Server using zero-bloat
  stdlib `zipfile` + `xml.etree.ElementTree` + `zlib` (with optional `pypdf` acceleration if installed),
  guarded against zip-bombs and memory spikes.
"""
from __future__ import annotations

import base64
import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

BINARY_DOC_EXTS = {".docx", ".xlsx", ".pptx", ".pdf"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_BINARY_DOC_BYTES = 8 * 1024 * 1024       # 8 MiB max raw file transfer
_MAX_UNZIPPED_XML_BYTES = 8 * 1024 * 1024    # 8 MiB zip-bomb ceiling per XML member


def is_binary_document_path(path: str | Path) -> bool:
    return Path(str(path or "")).suffix.lower() in BINARY_DOC_EXTS


def is_image_path(path: str | Path) -> bool:
    return Path(str(path or "")).suffix.lower() in IMAGE_EXTS


def image_mime_for_path(path: str | Path) -> str:
    ext = Path(str(path or "")).suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(ext, "image/png")


def _safe_read_zip_member(zf: zipfile.ZipFile, name: str, limit: int = _MAX_UNZIPPED_XML_BYTES) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > limit:
        raise ValueError(f"Thành phần tài liệu '{name}' quá lớn ({info.file_size} bytes).")
    with zf.open(info, "r") as fp:
        data = fp.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Thành phần tài liệu '{name}' vượt ngưỡng an toàn.")
    return data


# Reject any XML that declares a DTD or custom entities before parsing. Office
# OOXML parts never legitimately carry a <!DOCTYPE>/<!ENTITY>, so this blocks the
# classic "billion laughs" / entity-expansion and external-entity (XXE) attacks
# that `xml.etree.ElementTree` is otherwise vulnerable to — using stdlib only.
_DTD_MARKER = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _safe_fromstring(xml_bytes: bytes) -> "ET.Element":
    head = xml_bytes[:65536]
    if _DTD_MARKER.search(head):
        raise ValueError("Tài liệu chứa khai báo DTD/ENTITY không được phép (nguy cơ bom XML).")
    return ET.fromstring(xml_bytes)


def _bounded_inflate(data: bytes, limit: int = _MAX_UNZIPPED_XML_BYTES) -> bytes:
    """Decompress a zlib/raw-deflate stream with a hard output ceiling so a tiny
    compressed PDF stream cannot balloon into gigabytes of RAM (decompression bomb)."""
    for wbits in (zlib.MAX_WBITS, -15):
        try:
            dec = zlib.decompressobj(wbits)
            out = dec.decompress(data, limit + 1)
        except zlib.error:
            continue
        if len(out) > limit:
            raise ValueError("Luồng dữ liệu giải nén vượt ngưỡng an toàn (nghi bom nén).")
        return out
    raise zlib.error("Không giải nén được luồng dữ liệu.")


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _extract_docx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Tệp .docx không hợp lệ (thiếu word/document.xml).")
        xml_bytes = _safe_read_zip_member(zf, "word/document.xml")

    root = _safe_fromstring(xml_bytes)
    body = next((el for el in root.iter() if _local_tag(el.tag) == "body"), root)

    lines: list[str] = []

    def _para_text(p_el: ET.Element) -> str:
        parts: list[str] = []
        for node in p_el.iter():
            lt = _local_tag(node.tag)
            if lt == "t" and node.text:
                parts.append(node.text)
            elif lt == "tab":
                parts.append("\t")
            elif lt in ("br", "cr"):
                parts.append("\n")
        return "".join(parts).strip()

    for child in list(body):
        ct = _local_tag(child.tag)
        if ct == "p":
            txt = _para_text(child)
            if txt:
                lines.append(txt)
        elif ct == "tbl":
            for tr in child:
                if _local_tag(tr.tag) != "tr":
                    continue
                cells: list[str] = []
                for tc in tr:
                    if _local_tag(tc.tag) != "tc":
                        continue
                    cell_paras = [_para_text(p) for p in tc if _local_tag(p.tag) == "p"]
                    cells.append(" ".join(x for x in cell_paras if x))
                if any(cells):
                    lines.append(" | ".join(cells))
    return "\n".join(lines).strip()


def _col_letters_to_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in (cell_ref or "") if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _extract_xlsx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _safe_fromstring(_safe_read_zip_member(zf, "xl/sharedStrings.xml"))
            for si in ss_root:
                if _local_tag(si.tag) == "si":
                    txt = "".join(n.text or "" for n in si.iter() if _local_tag(n.tag) == "t")
                    shared.append(txt)

        sheet_titles: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            wb_root = _safe_fromstring(_safe_read_zip_member(zf, "xl/workbook.xml"))
            rels_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rels_root = _safe_fromstring(_safe_read_zip_member(zf, "xl/_rels/workbook.xml.rels"))
                for rel in rels_root:
                    rid = rel.attrib.get("Id", "")
                    tgt = (rel.attrib.get("Target") or "").lstrip("/")
                    if rid and tgt:
                        if not tgt.startswith("xl/"):
                            tgt = f"xl/{tgt}"
                        rels_map[rid] = tgt
            for idx, el in enumerate(wb_root.iter(), start=1):
                if _local_tag(el.tag) == "sheet":
                    sname = el.attrib.get("name") or f"Sheet {idx}"
                    rid = next((v for k, v in el.attrib.items() if k.endswith("id") and k != "sheetId"), "")
                    path = rels_map.get(rid) or f"xl/worksheets/sheet{idx}.xml"
                    if path in names:
                        sheet_titles.append((sname, path))

        if not sheet_titles:
            for n in sorted(names):
                if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"):
                    sheet_titles.append((Path(n).stem, n))

        sections: list[str] = []
        for title, spath in sheet_titles[:15]:
            s_root = _safe_fromstring(_safe_read_zip_member(zf, spath))
            rows_out: list[str] = []
            for row_el in s_root.iter():
                if _local_tag(row_el.tag) != "row":
                    continue
                vals_by_col: dict[int, str] = {}
                max_col = -1
                for c_el in row_el:
                    if _local_tag(c_el.tag) != "c":
                        continue
                    col_idx = _col_letters_to_index(c_el.attrib.get("r", ""))
                    if col_idx < 0 or col_idx > 60:
                        continue
                    ctype = c_el.attrib.get("t", "")
                    val_txt = ""
                    if ctype == "inlineStr":
                        val_txt = "".join(n.text or "" for n in c_el.iter() if _local_tag(n.tag) == "t")
                    else:
                        v_el = next((n for n in c_el if _local_tag(n.tag) == "v"), None)
                        raw_v = (v_el.text or "").strip() if v_el is not None else ""
                        if ctype == "s" and raw_v.isdigit():
                            si_idx = int(raw_v)
                            val_txt = shared[si_idx] if 0 <= si_idx < len(shared) else raw_v
                        elif ctype == "b":
                            val_txt = "TRUE" if raw_v == "1" else "FALSE"
                        else:
                            val_txt = raw_v
                    if val_txt:
                        vals_by_col[col_idx] = val_txt.replace("\n", " ").strip()
                        max_col = max(max_col, col_idx)
                if max_col >= 0:
                    ordered = [vals_by_col.get(i, "") for i in range(max_col + 1)]
                    rows_out.append(" | ".join(ordered).rstrip(" |"))
                if len(rows_out) >= 300:
                    rows_out.append("... [đã rút gọn các dòng tiếp theo]")
                    break
            if rows_out:
                sections.append(f"### Bảng: {title}\n" + "\n".join(rows_out))
    return "\n\n".join(sections).strip()


def _extract_pptx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        slides = sorted(
            n for n in zf.namelist()
            if n.startswith("ppt/slides/slide") and n.endswith(".xml")
        )
        out: list[str] = []
        for idx, sname in enumerate(slides[:60], start=1):
            root = _safe_fromstring(_safe_read_zip_member(zf, sname))
            texts = [el.text.strip() for el in root.iter() if _local_tag(el.tag) == "t" and el.text and el.text.strip()]
            if texts:
                out.append(f"### Slide {idx}\n" + "\n".join(texts))
    return "\n\n".join(out).strip()


def _decode_pdf_literal(s: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(s)
    while i < n:
        b = s[i]
        if b == 0x5C and i + 1 < n:  # backslash escape
            nxt = s[i + 1]
            mapping = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
            elif 48 <= nxt <= 55:  # octal \ddd
                oct_digits = bytes([nxt])
                j = i + 2
                while j < min(i + 4, n) and 48 <= s[j] <= 55:
                    oct_digits += bytes([s[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(b)
            i += 1
    raw_bytes = bytes(out)
    if raw_bytes.startswith(b"\xfe\xff"):
        return raw_bytes[2:].decode("utf-16-be", errors="replace")
    return raw_bytes.decode("latin-1", errors="replace")


def _decode_pdf_hex(hex_bytes: bytes) -> str:
    cleaned = re.sub(rb"\s+", b"", hex_bytes)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        raw = bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return ""
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    return raw.decode("utf-8", errors="replace")


def _extract_pdf(raw: bytes) -> str:
    # 1. Use pypdf if user installed it on the server
    try:
        import pypdf  # type: ignore[import-not-found]
        reader = pypdf.PdfReader(io.BytesIO(raw))
        pages = []
        for idx, page in enumerate(reader.pages[:80], start=1):
            t = (page.extract_text() or "").strip()
            if t:
                pages.append(f"--- Trang {idx} ---\n{t}")
        if pages:
            return "\n\n".join(pages).strip()
    except Exception:
        pass

    # 2. Zero-dependency stdlib PDF FlateDecode stream text extractor
    chunks: list[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
        stream_data = m.group(1)
        header_start = max(0, m.start() - 320)
        header = raw[header_start:m.start()]
        data = stream_data
        if b"FlateDecode" in header:
            try:
                data = _bounded_inflate(stream_data)
            except Exception:
                continue
        if b"BT" not in data:
            continue
        for bt_m in re.finditer(rb"BT\b(.*?)\bET", data, re.DOTALL):
            block = bt_m.group(1)
            pieces: list[str] = []
            for tok in re.finditer(rb"\((?:\\.|[^\\()])*\)|<([0-9A-Fa-f\s]+)>", block):
                full = tok.group(0)
                if full.startswith(b"(") and full.endswith(b")"):
                    pieces.append(_decode_pdf_literal(full[1:-1]))
                elif tok.group(1):
                    pieces.append(_decode_pdf_hex(tok.group(1)))
            line = "".join(pieces).strip()
            if line:
                chunks.append(line)
    text = "\n".join(chunks)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def extract_document_bytes(raw: bytes, filename: str, max_chars: int = 30_000) -> dict:
    """Parse binary Office/PDF bytes on the Server into clean readable text."""
    ext = Path(str(filename or "")).suffix.lower()
    if len(raw) > MAX_BINARY_DOC_BYTES:
        return {
            "ok": False,
            "error": f"Tệp tài liệu quá lớn ({len(raw) // 1024} KB, tối đa {MAX_BINARY_DOC_BYTES // (1024 * 1024)} MB).",
        }
    try:
        if ext == ".docx":
            text = _extract_docx(raw)
        elif ext == ".xlsx":
            text = _extract_xlsx(raw)
        elif ext == ".pptx":
            text = _extract_pptx(raw)
        elif ext == ".pdf":
            text = _extract_pdf(raw)
        else:
            text = raw.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Không đọc được nội dung tài liệu ({ext}): {exc}"}

    limit = max(500, min(int(max_chars or 30_000), 100_000))
    truncated = len(text) > limit
    clean = text[:limit]
    note = ""
    if not clean.strip() and ext == ".pdf":
        note = "Tệp PDF này không chứa lớp văn bản trực tiếp (có thể là bản scan ảnh)."
    res = {
        "ok": True,
        "format": ext.lstrip(".") or "text",
        "size": len(raw),
        "content": clean,
        "truncated": truncated,
        "parsed_on_server": True,
    }
    if note:
        res["note"] = note
    return res


def decode_and_extract_b64(content_b64: str, filename: str, max_chars: int = 30_000) -> dict:
    """Decode base64 payload sent by thin-client companion and extract text on the Server."""
    try:
        raw = base64.b64decode(content_b64, validate=False)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Dữ liệu tệp tải lên không hợp lệ: {exc}"}
    return extract_document_bytes(raw, filename=filename, max_chars=max_chars)


# ==================== Server-Side Office Generators (.docx & .xlsx) ====================

def _xml_esc(val: object) -> str:
    import html
    s = "" if val is None else str(val)
    # Strip control characters prohibited in XML 1.0
    s = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", s)
    return html.escape(s, quote=True)


def _index_to_col_letters(col_idx: int) -> str:
    n = max(0, int(col_idx)) + 1
    letters: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def build_docx_bytes(
    title: str = "",
    paragraphs: list[str] | None = None,
    table_rows: list[list[str]] | None = None,
) -> bytes:
    """Generate a standards-compliant Word (.docx) binary on the Server using pure stdlib."""
    body_parts: list[str] = []
    if title and str(title).strip():
        body_parts.append(
            f'<w:p><w:r><w:rPr><w:b/><w:sz w:val="32"/></w:rPr>'
            f'<w:t xml:space="preserve">{_xml_esc(title)}</w:t></w:r></w:p>'
        )
    for para in (paragraphs or []):
        for line in str(para or "").splitlines():
            body_parts.append(
                f'<w:p><w:r><w:t xml:space="preserve">{_xml_esc(line)}</w:t></w:r></w:p>'
            )
    if table_rows:
        tr_xml: list[str] = []
        for r_idx, row in enumerate(table_rows[:1000]):
            if not isinstance(row, (list, tuple)):
                continue
            tc_xml: list[str] = []
            for cell in row[:40]:
                bold_tag = "<w:rPr><w:b/></w:rPr>" if r_idx == 0 else ""
                tc_xml.append(
                    f'<w:tc><w:p><w:r>{bold_tag}<w:t xml:space="preserve">{_xml_esc(cell)}</w:t></w:r></w:p></w:tc>'
                )
            if tc_xml:
                tr_xml.append(f"<w:tr>{''.join(tc_xml)}</w:tr>")
        if tr_xml:
            body_parts.append(f"<w:tbl>{''.join(tr_xml)}</w:tbl>")

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        '</Relationships>'
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(body_parts)}<w:sectPr/></w:body>'
        '</w:document>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def build_xlsx_bytes(sheet_title: str = "Bang du lieu", rows: list[list[object]] | None = None) -> bytes:
    """Generate a standards-compliant Excel (.xlsx) workbook binary on the Server using pure stdlib."""
    clean_sheet = re.sub(r"[\[\]\*\?\/\\:]", " ", str(sheet_title or "Sheet 1")).strip()[:31] or "Sheet 1"
    shared: list[str] = []
    shared_index: dict[str, int] = {}
    row_xml_list: list[str] = []

    for r_idx, row in enumerate((rows or [])[:5000], start=1):
        if not isinstance(row, (list, tuple)):
            continue
        cells_xml: list[str] = []
        for c_idx, val in enumerate(row[:60]):
            col_ref = f"{_index_to_col_letters(c_idx)}{r_idx}"
            if val is None or val == "":
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cells_xml.append(f'<c r="{col_ref}"><v>{val}</v></c>')
                continue
            s_val = str(val)
            # Treat clean numeric strings (not starting with 0 like phone numbers) as numbers
            if re.fullmatch(r"-?(?:[1-9]\d*|0)(?:\.\d+)?", s_val.strip()):
                cells_xml.append(f'<c r="{col_ref}"><v>{s_val.strip()}</v></c>')
            else:
                idx = shared_index.get(s_val)
                if idx is None:
                    idx = len(shared)
                    shared.append(s_val)
                    shared_index[s_val] = idx
                cells_xml.append(f'<c r="{col_ref}" t="s"><v>{idx}</v></c>')
        row_xml_list.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{_xml_esc(clean_sheet)}" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        'Target="sharedStrings.xml"/>'
        '</Relationships>'
    )
    sst_items = "".join(f'<si><t xml:space="preserve">{_xml_esc(s)}</t></si>' for s in shared)
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared)}" uniqueCount="{len(shared)}">'
        f'{sst_items}</sst>'
    )
    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml_list)}</sheetData>'
        '</worksheet>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/sharedStrings.xml", sst_xml)
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml)
    return buf.getvalue()

