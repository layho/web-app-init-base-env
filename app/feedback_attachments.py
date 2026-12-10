"""Private, bounded image evidence and development documents for feedback."""
import base64
import binascii
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory
import zlib
from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parents[1] / "logs" / "feedback-attachments"
DOC_ROOT = Path(__file__).resolve().parents[1] / "logs" / "feedback-documents"
MAX_BYTES = 10 * 1024 * 1024
MAX_FILES = 9
MAX_TOTAL = 30 * 1024 * 1024
MAX_ENCODED = 4 * ((MAX_BYTES + 2) // 3)
DOC_MAX_FILES = 3
DOC_MAX_BYTES = 4 * 1024 * 1024
DOC_HTML_MAX_BYTES = 1536 * 1024
DOC_MAX_TOTAL = 8 * 1024 * 1024
DOC_MAX_ENCODED = 4 * ((DOC_MAX_BYTES + 2) // 3)
DOC_EXCERPT_BYTES = 12_000
DOC_BLOCK_START = "\n@@@BASE-DEVELOPMENT-DOCUMENTS-V1\n"
DOC_BLOCK_END = "\n@@@END-BASE-DEVELOPMENT-DOCUMENTS-V1"
ID = re.compile(r"[0-9a-f]{32}\Z")
_KEY = re.compile(r"[0-9a-f]{1,40}\Z")
_SAVED_FILE = re.compile(r"[0-9a-f]{32}\.(?:jpg|pdf|html)\Z|manifest\.json\Z")

def normalize(values):
    if len(values) > MAX_FILES:
        raise ValueError("最多上传9张截图")
    if any(not isinstance(value, str) or len(value) > MAX_ENCODED for value in values):
        raise ValueError("单张截图不得超过10MB")
    if sum(map(len, values)) > 4 * ((MAX_TOTAL + 2) // 3) + 4 * MAX_FILES:
        raise ValueError("截图总大小不得超过30MB")
    result = []
    total = 0
    for value in values:
        try:
            raw = base64.b64decode(value, validate=True)
            total += len(raw)
            if total > MAX_TOTAL:
                raise ValueError("截图总大小不得超过30MB")
            if not raw or len(raw) > MAX_BYTES:
                raise ValueError("单张截图不得超过10MB")
            with Image.open(io.BytesIO(raw)) as im:
                if im.format not in {"PNG", "JPEG", "WEBP"} or im.width * im.height > 20000000:
                    raise ValueError("仅支持PNG、JPG、WebP，且像素数不得超过2000万")
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((2560, 2560))
                out = io.BytesIO()
                im.save(out, "JPEG", quality=90)
                if out.tell() > MAX_BYTES:
                    raise ValueError("截图编码后超过限制")
                result.append(out.getvalue())
        except (binascii.Error, UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("无效截图文件") from exc
    return result

def save(scope, key, images):
    if scope not in {"feedback","rejection"} or not re.fullmatch(r"[0-9a-f]{1,40}", str(key)):
        raise ValueError("Invalid attachment scope")
    folder = ROOT / scope / str(key)
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.exists():
        raise ValueError("附件记录已存在")
    with TemporaryDirectory(dir=folder.parent) as tmp:
        staging = Path(tmp) / "data"
        staging.mkdir(mode=0o700)
        for image in images:
            path = staging / (secrets.token_hex(16) + ".jpg")
            with path.open("xb") as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(image)
        os.rename(staging, folder)
    return listing(scope,key)

def listing(scope,key):
    if scope not in {"feedback","rejection"} or not re.fullmatch(r"[0-9a-f]{1,40}", str(key)):
        return []
    folder = ROOT / scope / str(key)
    if not folder.is_dir() or folder.is_symlink():
        return []
    return [{"id":p.stem, "url":f"/api/v1/attachments/{scope}/{key}/{p.stem}"}
            for p in sorted(folder.glob("*.jpg")) if ID.fullmatch(p.stem) and p.is_file() and not p.is_symlink()]

def read(scope,key,id):
    if not ID.fullmatch(id) or not any(x["id"] == id for x in listing(scope,key)):
        raise FileNotFoundError()
    path=ROOT / scope / str(key) / (id+".jpg")
    fd=os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        raw=stream.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:
        raise ValueError("附件超限")
    return raw


def clean_document_name(name):
    """Return a display name and kind. Kind is pdf or html."""
    if not isinstance(name, str):
        raise ValueError("文档名称无效")
    cleaned = name.replace("\\", "/").split("/")[-1].strip()
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", cleaned)
    match = re.fullmatch(r"(.+?)\.(pdf|html|htm)", cleaned, flags=re.IGNORECASE)
    if not match or len(cleaned) > 160:
        raise ValueError("仅支持 PDF 架构文稿或 HTML 原型")
    base = match.group(1).strip(" .")
    if not base or base in {".", ".."} or "/" in base or "\\" in base:
        raise ValueError("文档名称无效")
    suffix = match.group(2).lower()
    kind = "pdf" if suffix == "pdf" else "html"
    return f"{base}.{suffix}", kind


def _validate_pdf(raw):
    if not raw.startswith(b"%PDF-") or len(raw) < 16:
        raise ValueError("仅支持 PDF 架构文稿或 HTML 原型")
    if b"%%EOF" not in raw[-20480:]:
        raise ValueError("PDF 文件不完整")
    if b"/Encrypt" in raw[:16384] or b"/Encrypt" in raw[-8192:]:
        raise ValueError("不支持加密 PDF")


def _validate_html(raw):
    if len(raw) > DOC_HTML_MAX_BYTES:
        raise ValueError("HTML 原型不得超过 1.5MB")
    if b"\x00" in raw:
        raise ValueError("不是可阅读的 HTML 原型")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("HTML 必须是 UTF-8 文本") from exc
    sample = text.lstrip()[:8000].lower()
    if sample.startswith("<svg") or sample.startswith("<?xml") or sample.startswith("<!doctype svg"):
        raise ValueError("仅支持 HTML 原型，不支持 SVG")
    if not re.search(r"<(?:!doctype\s+html|html|body|head|main|div|section|form|header|nav)\b", sample):
        raise ValueError("不是可阅读的 HTML 原型")
    return text.encode("utf-8")


def normalize_documents(values):
    """Validate base64 PDF architecture notes and HTML prototypes."""
    if not values:
        return []
    if len(values) > DOC_MAX_FILES:
        raise ValueError("最多上传 3 个开发文档")
    prepared = []
    encoded = 0
    for value in values:
        if not isinstance(value, dict):
            raise ValueError("开发文档无效")
        safe_name, kind = clean_document_name(value.get("name"))
        content = value.get("content")
        if not isinstance(content, str) or len(content) > DOC_MAX_ENCODED:
            raise ValueError("单个开发文档不得超过 4MB")
        encoded += len(content)
        prepared.append((safe_name, kind, content))
    if encoded > 4 * ((DOC_MAX_TOTAL + 2) // 3) + 4 * DOC_MAX_FILES:
        raise ValueError("开发文档总大小不得超过 8MB")
    result = []
    total = 0
    for safe_name, kind, content in prepared:
        try:
            raw = base64.b64decode(content, validate=True)
        except binascii.Error as exc:
            raise ValueError("开发文档无效") from exc
        total += len(raw)
        if not raw or len(raw) > DOC_MAX_BYTES:
            raise ValueError("单个开发文档不得超过 4MB")
        if total > DOC_MAX_TOTAL:
            raise ValueError("开发文档总大小不得超过 8MB")
        if kind == "pdf":
            _validate_pdf(raw)
        else:
            raw = _validate_html(raw)
        result.append({"name": safe_name, "kind": kind, "data": raw})
    return result


def _attachment_dir(root, key):
    if not _KEY.fullmatch(str(key)):
        raise ValueError("Invalid attachment scope")
    base = (root / "feedback").resolve()
    folder = base / str(key)
    if folder.is_symlink():
        raise ValueError("Invalid attachment scope")
    if folder.exists() and folder.resolve().parent != base:
        raise ValueError("Invalid attachment scope")
    return folder


def save_documents(key, documents):
    """Atomically store validated development documents for one feedback row."""
    if not documents:
        return []
    folder = _attachment_dir(DOC_ROOT, key)
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.exists():
        raise ValueError("附件记录已存在")
    with TemporaryDirectory(dir=folder.parent) as tmp:
        staging = Path(tmp) / "data"
        staging.mkdir(mode=0o700)
        manifest = []
        for doc in documents:
            ident = secrets.token_hex(16)
            ext = "pdf" if doc["kind"] == "pdf" else "html"
            path = staging / f"{ident}.{ext}"
            with path.open("xb") as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(doc["data"])
            digest = hashlib.sha256(doc["data"]).hexdigest()
            manifest.append({
                "id": ident, "name": doc["name"], "kind": doc["kind"],
                "bytes": len(doc["data"]), "sha256": digest, "version": digest,
            })
        meta = staging / "manifest.json"
        with meta.open("x", encoding="utf-8") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump({"files": manifest}, out, ensure_ascii=False)
        os.rename(staging, folder)
    return document_listing("feedback", key)


def remove_saved(kind, key):
    """Delete files this request created after a later save fails."""
    if kind not in {"images", "documents"}:
        raise ValueError("Invalid attachment scope")
    folder = _attachment_dir(ROOT if kind == "images" else DOC_ROOT, key)
    if not folder.exists() or folder.is_symlink() or not folder.is_dir():
        return
    for child in list(folder.iterdir()):
        if child.is_symlink() or not child.is_file() or not _SAVED_FILE.fullmatch(child.name):
            continue
        child.unlink()
    if not any(folder.iterdir()):
        folder.rmdir()


def _manifest(folder):
    path = folder / "manifest.json"
    if not path.is_file() or path.is_symlink():
        return []
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(65_536 + 1)
    if len(raw) > 65_536:
        raise ValueError("附件超限")
    record = json.loads(raw.decode("utf-8"))
    files = record.get("files") if isinstance(record, dict) else None
    if not isinstance(files, list) or len(files) > DOC_MAX_FILES:
        raise ValueError("开发文档无效")
    checked = []
    seen = set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("开发文档无效")
        ident, name, kind, size = item.get("id"), item.get("name"), item.get("kind"), item.get("bytes")
        if not isinstance(ident, str) or not ID.fullmatch(ident) or ident in seen:
            raise ValueError("开发文档无效")
        if kind not in {"pdf", "html"} or not isinstance(name, str) or not isinstance(size, int):
            raise ValueError("开发文档无效")
        if size < 1 or size > DOC_MAX_BYTES or len(name) > 160:
            raise ValueError("开发文档无效")
        entry = {"id": ident, "name": name, "kind": kind, "bytes": size}
        digest = item.get("sha256")
        version = item.get("version")
        if digest is not None or version is not None:
            if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or digest != version):
                raise ValueError("开发文档无效")
            entry["sha256"] = digest
            entry["version"] = version
        seen.add(ident)
        checked.append(entry)
    return checked


def _handoff_state(record):
    """What the agent prompt actually contains. The stored file is still complete."""
    if record.get("note") or not record.get("text"):
        return "no_text"
    if record.get("truncated") is True:
        return "excerpt"
    return "complete"


def _listing_handoff(key, files):
    records = []
    for item in files:
        try:
            meta, data = read_document("feedback", key, item["id"])
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        record = {"id": meta["id"], "text": ""}
        if meta["kind"] == "html":
            record["text"] = data.decode("utf-8", "replace")
        else:
            try:
                record["text"] = extract_pdf_text(data)
            except (ValueError, OSError, zlib.error):
                record["text"] = ""
            if not record["text"]:
                record["note"] = "no text"
        records.append(record)
    _bound_excerpts(records)
    return {record["id"]: _handoff_state(record) for record in records}


def document_listing(scope, key):
    if scope != "feedback":
        return []
    try:
        folder = _attachment_dir(DOC_ROOT, key)
    except ValueError:
        return []
    if not folder.is_dir() or folder.is_symlink():
        return []
    try:
        files = _manifest(folder)
    except (OSError, ValueError, json.JSONDecodeError, UnicodeError):
        return []
    states = _listing_handoff(key, files)
    return [{
        "id": item["id"], "name": item["name"], "kind": item["kind"], "bytes": item["bytes"],
        "url": f"/api/v1/development-documents/{scope}/{key}/{item['id']}",
        "handoff": states.get(item["id"], "unreadable"),
    } for item in files]


def read_document(scope, key, document_id):
    if scope != "feedback" or not ID.fullmatch(document_id or ""):
        raise FileNotFoundError()
    folder = _attachment_dir(DOC_ROOT, key)
    meta = next((item for item in _manifest(folder) if item["id"] == document_id), None)
    if meta is None:
        raise FileNotFoundError()
    ext = "pdf" if meta["kind"] == "pdf" else "html"
    path = folder / f"{document_id}.{ext}"
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(DOC_MAX_BYTES + 1)
    if len(raw) != meta["bytes"] or len(raw) > DOC_MAX_BYTES:
        raise ValueError("附件超限")
    return meta, raw


def _clip_text(text, budget):
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text, False
    clipped = raw[:max(budget, 0)]
    while clipped and (clipped[-1] & 0xC0) == 0x80:
        clipped = clipped[:-1]
    if clipped and (clipped[-1] & 0xC0) == 0xC0:
        clipped = clipped[:-1]
    return clipped.decode("utf-8", "ignore"), True


def _bound_excerpts(items, total=DOC_EXCERPT_BYTES):
    if not items:
        return
    share = total // len(items)
    budgets = []
    for item in items:
        budgets.append(min(len(item["text"].encode("utf-8")), share))
    leftover = total - sum(budgets)
    for index, item in enumerate(items):
        extra = min(leftover, len(item["text"].encode("utf-8")) - budgets[index])
        budgets[index] += max(extra, 0)
        leftover -= max(extra, 0)
    for item, budget in zip(items, budgets):
        text, truncated = _clip_text(item["text"], budget)
        item["text"] = text
        if truncated:
            item["truncated"] = True


def _inflate(raw):
    if len(raw) > 8_000_000:
        return None
    decomp = zlib.decompressobj()
    out = bytearray()
    limit = 1_500_000
    try:
        for offset in range(0, len(raw), 8192):
            if len(out) >= limit:
                break
            out += decomp.decompress(raw[offset:offset + 8192], limit - len(out))
        if len(out) < limit:
            out += decomp.flush()[:limit - len(out)]
    except zlib.error:
        return None
    return bytes(out[:limit])


_STREAM_FILTER = re.compile(br"/Filter\s*(\[[^\]]*\]|/[A-Za-z0-9]+)")
_OBJECT_START = re.compile(br"(?:^|[\r\n])[ \t]*\d+[ \t]+\d+[ \t]+obj\b")
_FONT_SELECTION = re.compile(br"/([^\s/()<>\[\]{}%]+)\s+[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s+Tf(?=\s|$)")


def _iter_streams(data):
    pos = 0
    found = 0
    produced = 0
    while found < 200 and pos < len(data):
        start = data.find(b"stream", pos)
        if start < 0:
            return
        if start and data[start - 1] not in b"\r\n \t":
            pos = start + 6
            continue
        marker = start + 6
        if data[marker:marker + 2] == b"\r\n":
            body = marker + 2
        elif marker < len(data) and data[marker:marker + 1] in (b"\n", b"\r"):
            body = marker + 1
        else:
            pos = marker
            continue
        header = _OBJECT_START.split(data[max(0, start - 800):start])[-1]
        if b"<<" not in header and b"/Length" not in header:
            pos = body
            continue
        length = None
        length_field = re.search(br"/Length\s+(\d{1,8})(?!\d)(?!\s+\d+\s+R\b)", header)
        if length_field:
            length = int(length_field.group(1))
        if length is not None and 0 <= length <= 8_000_000 and body + length <= len(data):
            raw = data[body:body + length]
            pos = body + length
        else:
            end = data.find(b"endstream", body)
            if end < 0 or end - body > 8_000_000:
                pos = body
                continue
            raw = data[body:end]
            if raw.endswith(b"\r\n"):
                raw = raw[:-2]
            elif raw.endswith((b"\n", b"\r")):
                raw = raw[:-1]
            pos = end + len(b"endstream")
        filter_field = _STREAM_FILTER.search(header)
        filters = re.findall(br"/([A-Za-z0-9]+)", filter_field.group(1)) if filter_field else []
        if filters and filters[0] in {b"ASCII85Decode", b"A85"}:
            try:
                raw = base64.a85decode(raw.rstrip(), adobe=True)
            except (ValueError, OverflowError):
                continue
            filters = filters[1:]
        if filters in ([b"FlateDecode"], [b"Fl"]):
            decoded = _inflate(raw)
        elif not filters:
            decoded = raw
        else:
            continue
        if decoded is None:
            continue
        found += 1
        produced += len(decoded)
        if produced > 6_000_000:
            return
        yield decoded


def _codepoints(hexstr):
    if len(hexstr) % 2:
        hexstr = hexstr[:-1]
    try:
        raw = bytes.fromhex(hexstr)
    except ValueError:
        return ""
    chars = []
    for offset in range(0, len(raw) - 1, 2):
        code = int.from_bytes(raw[offset:offset + 2], "big")
        if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            return ""
        chars.append(chr(code))
    if len(raw) == 1 and raw[0] >= 32:
        return chr(raw[0])
    return "".join(chars)


def _cmap(decoded):
    if b"beginbfchar" not in decoded and b"beginbfrange" not in decoded:
        return {}
    text = decoded.decode("latin-1", "replace")
    mapping = {}
    for block in re.finditer(r"beginbfchar(.*?)endbfchar", text, re.S):
        for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block.group(1)):
            mapping.setdefault(src.lower(), _codepoints(dst))
    for block in re.finditer(r"beginbfrange(.*?)endbfrange", text, re.S):
        for src, end, dst in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block.group(1)):
            start_n, end_n, dest_n = int(src, 16), int(end, 16), int(dst, 16)
            if not 0 <= end_n - start_n <= 64:
                continue
            width = len(src)
            for offset, code in enumerate(range(start_n, end_n + 1)):
                if dest_n + offset > 0x10FFFF:
                    break
                mapping.setdefault(f"{code:0{width}x}", chr(dest_n + offset))
    return mapping


def _read_literal(data, index):
    index += 1
    out = bytearray()
    depth = 1
    while index < len(data) and depth:
        char = data[index]
        if char == 0x5C:
            index += 1
            if index >= len(data):
                break
            escaped = data[index]
            mapped = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12,
                      ord("("): 40, ord(")"): 41, ord("\\"): 92}
            if escaped in mapped:
                out.append(mapped[escaped])
                index += 1
            elif escaped in b"\r\n":
                index += 1
                if escaped == 13 and index < len(data) and data[index] == 10:
                    index += 1
            elif 48 <= escaped <= 55:
                octal = bytearray((escaped,))
                index += 1
                for _ in range(2):
                    if index < len(data) and 48 <= data[index] <= 55:
                        octal.append(data[index])
                        index += 1
                    else:
                        break
                out.append(int(octal, 8) & 0xFF)
            else:
                out.append(escaped)
                index += 1
            continue
        if char == 0x28:
            depth += 1
            out.append(char)
            index += 1
            continue
        if char == 0x29:
            depth -= 1
            if depth:
                out.append(char)
            index += 1
            continue
        out.append(char)
        index += 1
    return bytes(out), index


def _read_hex(data, index):
    index += 1
    chars = []
    while index < len(data) and data[index] != 0x3E:
        if data[index] not in b" \t\r\n":
            chars.append(chr(data[index]))
        index += 1
    if index < len(data) and data[index] == 0x3E:
        index += 1
    hexstr = "".join(chars)
    if len(hexstr) % 2:
        hexstr += "0"
    try:
        raw = bytes.fromhex(hexstr)
    except ValueError:
        raw = b""
    return raw, index


def _as_text(raw, mapping, ucs2=False):
    if not raw:
        return ""
    if ucs2:
        return raw.decode("utf-16-be", errors="replace")
    if mapping:
        width = len(next(iter(mapping)))
        hexed = raw.hex()
        if width and all(len(key) == width for key in mapping) and len(hexed) % width == 0:
            chars = []
            matched = True
            for offset in range(0, len(hexed), width):
                piece = mapping.get(hexed[offset:offset + width])
                if piece is None:
                    matched = False
                    break
                chars.append(piece)
            if matched and any(chars):
                return "".join(chars)
    if raw.startswith(b"\xfe\xff") and len(raw) % 2 == 0:
        try:
            return raw[2:].decode("utf-16-be")
        except UnicodeDecodeError:
            return ""
    if raw.startswith(b"\xff\xfe") and len(raw) % 2 == 0:
        try:
            return raw[2:].decode("utf-16-le")
        except UnicodeDecodeError:
            return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _skip_atom(data, index):
    while index < len(data) and data[index] not in b" \t\r\n()<>[]{}/%":
        index += 1
    return index


def _next_operator(data, index):
    while index < len(data) and data[index] in b" \t\r\n":
        index += 1
    if index >= len(data) or data[index] in b"()<>[]{}/%":
        return b"", index
    end = _skip_atom(data, index)
    return data[index:end], end


def _showing_parts(content, mapping, ucs2_fonts):
    parts = []
    index = 0
    size = len(content)
    ucs2 = False
    while index < size and len(parts) < 4000:
        char = content[index]
        if char == 0x2F:
            selection = _FONT_SELECTION.match(content, index)
            if selection:
                ucs2 = selection.group(1) in ucs2_fonts
                index = selection.end()
                continue
        if char == 0x28:
            raw, index = _read_literal(content, index)
            operator, _ = _next_operator(content, index)
            if operator in {b"Tj", b"'", b'"', b"TJ"}:
                parts.append(_as_text(raw, mapping, ucs2))
            continue
        if char == 0x3C and index + 1 < size and content[index + 1] != 0x3C:
            raw, index = _read_hex(content, index)
            operator, _ = _next_operator(content, index)
            if operator in {b"Tj", b"'", b'"', b"TJ"}:
                parts.append(_as_text(raw, mapping, ucs2))
            continue
        if char == 0x5B:
            index += 1
            pieces = []
            while index < size and content[index] != 0x5D:
                if content[index] in b" \t\r\n":
                    index += 1
                    continue
                if content[index] == 0x28:
                    raw, index = _read_literal(content, index)
                    pieces.append(_as_text(raw, mapping, ucs2))
                    continue
                if content[index] == 0x3C and index + 1 < size and content[index + 1] != 0x3C:
                    raw, index = _read_hex(content, index)
                    pieces.append(_as_text(raw, mapping, ucs2))
                    continue
                if content[index] in b"+-.0123456789":
                    start = index
                    index = _skip_atom(content, index + 1 if content[index] in b"+-" else index)
                    try:
                        number = float(content[start:index])
                    except ValueError:
                        number = 0
                    if number <= -80 and pieces and not pieces[-1].endswith(" "):
                        pieces.append(" ")
                    continue
                index = max(_skip_atom(content, index), index + 1)
            if index < size and content[index] == 0x5D:
                index += 1
            operator, _ = _next_operator(content, index)
            if operator == b"TJ" and any(pieces):
                parts.append("".join(pieces))
            continue
        index += 1
    text = "\n".join(part for part in parts if part).replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text.encode("utf-8")) > 200_000:
        text, _ = _clip_text(text, 200_000)
    return text


def _readable(text):
    sample = text[:4000]
    if not sample.strip():
        return False
    bad = 0
    for char in sample:
        code = ord(char)
        if code < 32 and char not in "\n\r\t":
            bad += 1
        elif char == "\ufffd" or 0xE000 <= code <= 0xF8FF:
            bad += 1
    return bad / len(sample) < 0.15


def extract_pdf_text(data):
    """Extract text operators and simple ToUnicode maps. Empty when none are readable."""
    if not isinstance(data, (bytes, bytearray)) or not bytes(data).startswith(b"%PDF-"):
        raise ValueError("仅支持 PDF 架构文稿或 HTML 原型")
    data = bytes(data)
    # Named Type 0 fonts with UniGB-UCS2 use big-endian Unicode character codes
    # even when the text operands have no BOM or embedded ToUnicode map.
    ucs2_fonts = set(re.findall(
        br"/Encoding\s*/UniGB-UCS2-[HV]\s*/Name\s*/([^\s/<>\[\]()]+)", data
    ))
    streams = list(_iter_streams(data))
    mapping = {}
    for decoded in streams:
        for key, value in _cmap(decoded).items():
            mapping.setdefault(key, value)
    chunks = []
    for decoded in streams:
        if b"Tj" not in decoded and b"TJ" not in decoded and b"'" not in decoded:
            continue
        chunk = _showing_parts(decoded, mapping, ucs2_fonts)
        if chunk:
            chunks.append(chunk)
    text = "\n".join(chunks).strip()
    return text if _readable(text) else ""


def _document_records(key):
    records = []
    for item in document_listing("feedback", key):
        try:
            meta, data = read_document("feedback", key, item["id"])
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        digest = hashlib.sha256(data).hexdigest()
        if meta.get("sha256") not in (None, digest) or meta.get("version") not in (None, digest):
            continue
        record = {
            "id": meta["id"], "key": str(key), "name": meta["name"], "kind": meta["kind"],
            "bytes": len(data), "sha256": digest, "version": digest, "text": "",
        }
        if meta["kind"] == "html":
            record["text"] = data.decode("utf-8", "replace")
        else:
            try:
                record["text"] = extract_pdf_text(data)
            except (ValueError, OSError, zlib.error):
                record["text"] = ""
            if not record["text"]:
                record["note"] = "这个 PDF 没有可提取的文本层。"
        records.append(record)
    _bound_excerpts(records)
    return records


def development_document_parts(scope, key):
    """Return the agent lead line and the machine-readable document block."""
    if scope != "feedback":
        return "", ""
    records = _document_records(key)
    if not records:
        return "", ""
    names = ", ".join(f"{item['name']} ({'PDF' if item['kind'] == 'pdf' else 'HTML'})" for item in records)
    lead = ("Development documents: " + names
            + ". Read these documents and use them as the design reference before changing code.")
    payload = json.dumps({"schema": 1, "files": records}, ensure_ascii=False, separators=(",", ":"))
    block = DOC_BLOCK_START + payload + DOC_BLOCK_END + "\n"
    return lead, block


def _document_reference(item):
    """Return the immutable file identity, False when the identity is present but invalid, or None."""
    present = [item.get(name) is not None for name in ("id", "key", "sha256", "version", "bytes")]
    if not any(present):
        return None
    if not all(present):
        return False
    ident, key, digest, version, size = (item.get("id"), item.get("key"), item.get("sha256"),
                                          item.get("version"), item.get("bytes"))
    if (not isinstance(ident, str) or not ID.fullmatch(ident)
            or not isinstance(key, str) or not _KEY.fullmatch(key)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or digest != version or type(size) is not int or not 1 <= size <= DOC_MAX_BYTES):
        return False
    return {"id": ident, "key": key, "sha256": digest, "version": version, "bytes": size}


def split_development_documents(body):
    """Separate the document block from the requirement the agent must still see."""
    if not isinstance(body, str):
        return "", None
    start = body.rfind(DOC_BLOCK_START)
    if start < 0:
        return body, None
    stop = body.find(DOC_BLOCK_END, start + len(DOC_BLOCK_START))
    if stop < 0:
        return body, None
    raw = body[start + len(DOC_BLOCK_START):stop]
    if len(raw) > 80_000:
        return body, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return body, None
    files = parsed.get("files") if isinstance(parsed, dict) and parsed.get("schema") == 1 else None
    if not isinstance(files, list) or not files or len(files) > DOC_MAX_FILES:
        return body, None
    records = []
    for item in files:
        if not isinstance(item, dict):
            return body, None
        name, kind, text = item.get("name"), item.get("kind"), item.get("text")
        if (not isinstance(name, str) or not isinstance(text, str) or kind not in {"pdf", "html"}
                or len(name) > 180 or "\n" in name or "\r" in name):
            return body, None
        record = {"name": name, "kind": kind, "text": text}
        reference = _document_reference(item)
        if reference is False:
            return body, None
        if reference:
            record.update(reference)
        note = item.get("note")
        if isinstance(note, str) and note and len(note) <= 300 and "\n" not in note and "\r" not in note:
            record["note"] = note
        if item.get("truncated") is True:
            record["truncated"] = True
        records.append(record)
    _bound_excerpts(records)
    visible = body[:start] + body[stop + len(DOC_BLOCK_END):]
    return visible, records
