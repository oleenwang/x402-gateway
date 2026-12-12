"""Deterministic document / table / invoice processing for the x402 gateway.

Everything here is pure Python standard library:

* no shell execution, no subprocess, no network access, no temp files;
* no imports beyond ``csv``, ``io``, ``re``, ``zipfile``, ``xml.etree``,
  ``zlib``, ``datetime`` and friends;
* output is produced by rule-based code, so results are reproducible. When a
  field cannot be determined with confidence the function returns candidates
  and a low confidence score instead of inventing a value.

Optional acceleration: if ``pypdf`` happens to be installed, PDF text is taken
from it; otherwise a minimal pure-Python PDF text scraper is used and, when even
that cannot recover readable text, a clear ``501`` error with a fix hint is
returned. The service still runs correctly with no PDF library at all.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import os
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.etree import ElementTree as ET

# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class ProcessorError(Exception):
    """A user-facing processing failure mapped to an HTTP status by server.py."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 400,
        hint: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)
        self.hint = hint
        self.extra = extra or {}


PDF_HINT = (
    "This server has no PDF text library installed, and the built-in minimal "
    "PDF scraper could not recover readable text from this file (it handles "
    "plain text-stream PDFs only, not CID/CJK fonts, scanned images or "
    "encrypted files). Install pypdf on the server: `pip install pypdf`, then "
    "restart. Scanned PDFs still need OCR before upload."
)


# --------------------------------------------------------------------------- #
# Text decoding helpers
# --------------------------------------------------------------------------- #

_NA_TOKENS = frozenset(
    {
        "",
        "-",
        "--",
        "---",
        "n/a",
        "na",
        "n.a.",
        "null",
        "none",
        "nil",
        "nan",
        "#n/a",
        "n/a.",
    }
)

_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def looks_binary(data: bytes, sample_limit: int = 65536) -> bool:
    """Heuristic: is this byte string probably not text?"""
    sample = data[:sample_limit]
    if not sample:
        return False
    if b"\x00" in sample and not sample.startswith(_UTF16_BOMS):
        return True
    control = sum(1 for byte in sample if byte < 9 or (13 < byte < 32))
    return control / len(sample) > 0.02


def decode_text(
    data: bytes, declared_charset: Optional[str] = None
) -> Tuple[str, str, List[str]]:
    """Decode bytes as text. Returns ``(text, encoding, warnings)``."""
    warnings: List[str] = []
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", "replace"), "utf-8-sig", warnings
    if data.startswith(b"\xff\xfe"):
        return data.decode("utf-16-le", "replace"), "utf-16-le", warnings
    if data.startswith(b"\xfe\xff"):
        return data.decode("utf-16-be", "replace"), "utf-16-be", warnings

    if declared_charset:
        charset = declared_charset.strip().strip('"').lower()
        if charset in {"utf-8", "utf8", "us-ascii", "ascii", "cp1252", "latin-1", "iso-8859-1"}:
            try:
                return data.decode(charset, "strict"), charset, warnings
            except (LookupError, UnicodeDecodeError) as exc:
                warnings.append(f"declared charset {charset!r} failed: {exc}")
        else:
            warnings.append(f"ignoring unsupported charset declaration {charset!r}")

    for encoding in ("utf-8", "cp1252"):
        try:
            return data.decode(encoding, "strict"), encoding, warnings
        except UnicodeDecodeError:
            continue
    warnings.append("decoded as latin-1 with replacement characters")
    return data.decode("latin-1", "replace"), "latin-1", warnings


def _clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x00", "").replace("\ufeff", "")
    text = re.sub(r"[ \t\u00a0]+\n", "\n", text)
    return text


def _truncate(text: str, max_chars: int) -> Tuple[str, bool]:
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars], True
    return text, False


def word_count(text: str) -> int:
    return len(re.findall(r"\S+", text))


# --------------------------------------------------------------------------- #
# Document type detection
# --------------------------------------------------------------------------- #

_TEXT_EXTENSIONS = {
    ".txt",
    ".text",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".tab",
    ".json",
    ".jsonl",
    ".ndjson",
    ".log",
    ".yaml",
    ".yml",
    ".xml",
    ".ini",
    ".cfg",
}

_UNSUPPORTED_EXTENSIONS = {
    ".doc": "legacy Word .doc is not supported; save as .docx or export to PDF",
    ".xls": "legacy Excel .xls is not supported; save as .xlsx or CSV",
    ".xlsx": "spreadsheets are not supported by /v1/text/extract; export to CSV and use /v1/table/normalize",
    ".pptx": "presentations are not supported; export to PDF or text",
    ".rtf": "RTF is not supported; save as .docx or plain text",
    ".html": "HTML is not supported; send the extracted text instead",
    ".htm": "HTML is not supported; send the extracted text instead",
    ".png": "images are not supported (no OCR in this service)",
    ".jpg": "images are not supported (no OCR in this service)",
    ".jpeg": "images are not supported (no OCR in this service)",
}


def safe_filename(name: Optional[str]) -> Optional[str]:
    """Reduce a client-supplied filename to a display-only basename.

    The result is never used to build a filesystem path; this only stops odd
    values from landing in JSON responses.
    """
    if not name:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return base[:120] or None


def detect_kind(
    data: bytes, name: Optional[str] = None, content_type: Optional[str] = None
) -> str:
    """Classify the payload as ``pdf``, ``docx`` or ``text``.

    Raises :class:`ProcessorError` (415) for anything this service cannot read.
    """
    extension = os.path.splitext(name or "")[1].lower()
    ctype = (content_type or "").split(";", 1)[0].strip().lower()

    if extension in _UNSUPPORTED_EXTENSIONS:
        raise ProcessorError(
            "unsupported_media_type",
            _UNSUPPORTED_EXTENSIONS[extension],
            415,
            hint="Supported inputs: .pdf, .docx, .txt, .md, .csv, .tsv, .json, .log.",
        )

    if data.startswith(b"%PDF-"):
        return "pdf"
    if extension == ".pdf" or ctype == "application/pdf":
        raise ProcessorError(
            "unsupported_media_type",
            "the payload does not start with the %PDF- signature",
            415,
            hint="Send the raw PDF bytes, not a base64 or URL reference.",
        )
    if data.startswith(b"PK\x03\x04"):
        return "docx"
    if extension == ".docx" or ctype == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ):
        raise ProcessorError(
            "unsupported_media_type",
            "expected a .docx (ZIP) container but the payload is not a ZIP archive",
            415,
        )
    if extension in _TEXT_EXTENSIONS or ctype.startswith("text/"):
        return "text"
    if ctype in {
        "application/json",
        "application/x-ndjson",
        "application/csv",
        "application/octet-stream",
        "application/x-www-form-urlencoded",
    }:
        return "text"
    if looks_binary(data):
        raise ProcessorError(
            "unsupported_media_type",
            "the payload is binary and its type could not be determined",
            415,
            hint="Declare a filename (?filename=report.pdf) or send text/PDF/DOCX.",
        )
    return "text"


# --------------------------------------------------------------------------- #
# DOCX
# --------------------------------------------------------------------------- #

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"
_MAX_ZIP_ENTRIES = 2000
_MAX_ZIP_UNCOMPRESSED = 64 * 1024 * 1024


def _check_zip_safety(archive: zipfile.ZipFile) -> None:
    entries = archive.infolist()
    if len(entries) > _MAX_ZIP_ENTRIES:
        raise ProcessorError(
            "unsupported_media_type",
            f"archive has {len(entries)} entries (limit {_MAX_ZIP_ENTRIES})",
            413,
        )
    total = 0
    for info in entries:
        name = info.filename
        if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
            raise ProcessorError(
                "unsupported_media_type", "archive contains an unsafe member path", 415
            )
        total += info.file_size
        if total > _MAX_ZIP_UNCOMPRESSED:
            raise ProcessorError(
                "unsupported_media_type",
                "archive expands beyond the 64 MiB safety limit",
                413,
            )


def _paragraph_text(paragraph: ET.Element) -> str:
    parts: List[str] = []
    for node in paragraph.iter():
        if node.tag == W + "t":
            parts.append(node.text or "")
        elif node.tag == W + "tab":
            parts.append("\t")
        elif node.tag in (W + "br", W + "cr"):
            parts.append("\n")
    return "".join(parts)


def _paragraph_style(paragraph: ET.Element) -> Optional[str]:
    properties = paragraph.find(W + "pPr")
    if properties is None:
        return None
    style = properties.find(W + "pStyle")
    if style is None:
        return None
    return style.get(W + "val")


def extract_docx(data: bytes) -> Dict[str, Any]:
    """Extract text from a .docx using ZIP + WordprocessingML XML parsing."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ProcessorError(
            "unsupported_media_type", f"not a valid ZIP/.docx container: {exc}", 415
        )
    with archive:
        _check_zip_safety(archive)
        try:
            xml_bytes = archive.read("word/document.xml")
        except KeyError:
            raise ProcessorError(
                "unsupported_media_type",
                "ZIP archive has no word/document.xml, so it is not a .docx",
                415,
            ) from None
        member_count = len(archive.infolist())

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ProcessorError(
            "invalid_input", f"word/document.xml is not well-formed XML: {exc}", 400
        ) from None

    paragraphs: List[str] = []
    headings: List[str] = []
    table_count = 0
    for element in root.iter():
        if element.tag == W + "tbl":
            table_count += 1
        elif element.tag == W + "p":
            text = _paragraph_text(element)
            paragraphs.append(text)
            style = _paragraph_style(element)
            if style and style.lower().startswith("heading") and text.strip():
                headings.append(text.strip())

    text = "\n".join(paragraphs)
    text = re.sub(r"\n{3,}", "\n\n", text).strip("\n")
    return {
        "text": text,
        "format": "docx",
        "paragraphs": len(paragraphs),
        "tables": table_count,
        "headings": headings[:50],
        "zipEntries": member_count,
    }


# --------------------------------------------------------------------------- #
# PDF: optional pypdf, else a minimal pure-Python text scraper
# --------------------------------------------------------------------------- #

_PDF_STRING_RE = re.compile(r"\((?:\\.|[^\\()])*\)")
_PDF_TOKEN_RE = re.compile(
    rb"""
      (?P<arr>\[(?:[^\[\]\\]|\\.)*\])
    | (?P<str>\((?:[^()\\]|\\.)*\))
    | (?P<nl>T\*|TD|Td|ET)
    | (?P<op>T[Jj]|'|")
    """,
    re.VERBOSE | re.DOTALL,
)
_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page[^s]")
_PDF_STREAM_OBJ_RE = re.compile(rb"stream\r?\n")
_MAX_PDF_STREAMS = 500
_MAX_PDF_DECODED = 8 * 1024 * 1024


def _pdf_unescape(raw: bytes) -> str:
    """Decode a PDF literal string body ``(...)`` (without the parentheses)."""
    out = bytearray()
    index = 0
    length = len(raw)
    while index < length:
        byte = raw[index]
        if byte != 0x5C:  # backslash
            out.append(byte)
            index += 1
            continue
        index += 1
        if index >= length:
            break
        escape = raw[index]
        simple = {0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12}
        if escape in simple:
            out.append(simple[escape])
            index += 1
        elif 0x30 <= escape <= 0x37:  # octal \ddd
            digits = bytearray()
            while index < length and len(digits) < 3 and 0x30 <= raw[index] <= 0x37:
                digits.append(raw[index])
                index += 1
            out.append(int(digits.decode("ascii"), 8) & 0xFF)
        elif escape in (0x0A, 0x0D):  # line continuation
            index += 1
            if escape == 0x0D and index < length and raw[index] == 0x0A:
                index += 1
        else:
            out.append(escape)
            index += 1
    # PDFDocEncoding is close enough to latin-1 for best-effort extraction.
    return bytes(out).decode("latin-1", "replace")


def _pdf_content_streams(data: bytes) -> Iterable[bytes]:
    """Yield the raw ``stream ... endstream`` payloads of a PDF, best effort."""
    offset = 0
    produced = 0
    while produced < _MAX_PDF_STREAMS:
        match = _PDF_STREAM_OBJ_RE.search(data, offset)
        if not match:
            return
        start = match.end()
        if data[max(0, match.start() - 3) : match.start()] == b"end":
            # Matched the tail of "endstream": not a stream start.
            offset = start
            continue
        end = data.find(b"endstream", start)
        if end < 0:
            return
        raw = data[start:end]
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith((b"\n", b"\r")):
            raw = raw[:-1]
        produced += 1
        offset = end + len(b"endstream")
        yield raw


def _pdf_inflate(stream: bytes) -> bytes:
    """Inflate a FlateDecode stream; return it unchanged when not compressed."""
    if not stream:
        return b""
    # zlib streams start with 0x78 for the common default/window presets.
    if stream[0] == 0x78:
        try:
            return zlib.decompress(stream)
        except zlib.error:
            try:
                return zlib.decompressobj().decompress(stream)
            except zlib.error:
                return b""
    return stream


def _pdf_text_from_content(content: bytes) -> str:
    """Collect text from PDF content-stream operators (Tj, TJ, ', ")."""
    pieces: List[str] = []
    pending: List[str] = []
    for match in _PDF_TOKEN_RE.finditer(content):
        kind = match.lastgroup
        token = match.group()
        if kind == "str":
            pending.append(_pdf_unescape(token[1:-1]))
        elif kind == "arr":
            for string_match in _PDF_STRING_RE.finditer(token):
                pending.append(_pdf_unescape(string_match.group()[1:-1]))
        elif kind == "nl":
            if pending:
                pieces.append("".join(pending))
                pending = []
            pieces.append("\n")
        else:  # Tj / TJ / ' / " : commit buffered strings
            if pending:
                pieces.append("".join(pending))
                pending = []
    if pending:
        pieces.append("".join(pending))
    text = "".join(pieces)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _pdf_metadata_minimal(data: bytes) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "pdfVersion": data[:8].decode("latin-1", "replace").strip(),
        "pages": len(_PDF_PAGE_RE.findall(data)),
    }
    producer = re.search(rb"/Producer\s*\(((?:\\.|[^\\()])*)\)", data)
    if producer:
        try:
            meta["producer"] = _pdf_unescape(producer.group(1))[:200]
        except Exception:  # pragma: no cover - defensive
            pass
    return meta


def _extract_pdf_minimal(data: bytes) -> Tuple[str, Dict[str, Any]]:
    chunks: List[str] = []
    decoded_total = 0
    notes: List[str] = []
    for stream in _pdf_content_streams(data):
        payload = _pdf_inflate(stream)
        decoded_total += len(payload)
        if decoded_total > _MAX_PDF_DECODED:
            notes.append("stopped after 8 MiB of decoded content streams")
            break
        chunk = _pdf_text_from_content(payload)
        if chunk:
            chunks.append(chunk)
    text = "\n".join(chunks)
    text = _clean_text(text).strip()
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\n\t")
    ratio = printable / len(text) if text else 0.0
    if len(text.strip()) < 3 or ratio < 0.6:
        raise ProcessorError(
            "pdf_text_unavailable",
            "could not recover readable text from this PDF with the built-in "
            "minimal extractor",
            501,
            hint=PDF_HINT,
            extra={"extractor": "pure_python_minimal"},
        )
    notes.append("built-in minimal PDF scraper; install pypdf for higher fidelity")
    return text, {"extractor": "pure_python_minimal", "notes": notes}


def extract_pdf(data: bytes) -> Dict[str, Any]:
    """Extract text from a PDF, degrading gracefully without a PDF library.

    Order of attempts: pypdf (if installed) -> built-in minimal scraper ->
    ``501`` with an actionable hint. Image-only/scanned PDFs end in the 501
    branch because this service intentionally ships no OCR.
    """
    if re.search(rb"/Encrypt\b", data):
        raise ProcessorError(
            "pdf_encrypted",
            "this PDF is encrypted (password-protected) and cannot be read",
            501,
            hint=PDF_HINT,
            extra={"extractor": "none"},
        )

    trailing_eof = b"%%EOF" in data[-2048:]
    text = ""
    extractor = "none"
    notes: List[str] = []
    metadata: Dict[str, Any] = {}

    try:
        import pypdf  # type: ignore
    except ImportError:
        pypdf = None

    if pypdf is not None:
        try:
            reader = pypdf.PdfReader(io.BytesIO(data))
            if getattr(reader, "is_encrypted", False):
                try:
                    reader.decrypt("")
                except Exception:
                    raise ProcessorError(
                        "pdf_encrypted",
                        "this PDF is encrypted (password-protected) and cannot be read",
                        501,
                        hint=PDF_HINT,
                    ) from None
            pages = reader.pages
            text = "\n".join((page.extract_text() or "") for page in pages)
            extractor = "pypdf"
            notes.append(f"pypdf {getattr(pypdf, '__version__', 'unknown')}")
            metadata = {"pages": len(pages)}
        except ProcessorError:
            raise
        except Exception as exc:  # malformed PDFs -> try the minimal scraper
            notes.append(f"pypdf failed ({type(exc).__name__}: {exc}); falling back")
            text = ""
            metadata = {}

    if not text.strip():
        text, minimal_meta = _extract_pdf_minimal(data)
        extractor = minimal_meta["extractor"]
        notes.extend(minimal_meta["notes"])
        metadata = _pdf_metadata_minimal(data)

    text = _clean_text(text).strip()
    meta: Dict[str, Any] = metadata or _pdf_metadata_minimal(data)
    meta.setdefault("pdfVersion", _pdf_metadata_minimal(data)["pdfVersion"])
    meta["extractor"] = extractor
    meta["notes"] = notes
    meta["sawEofMarker"] = trailing_eof
    flat: Dict[str, Any] = {"text": text, "format": "pdf"}
    flat.update(meta)
    return flat


# --------------------------------------------------------------------------- #
# /v1/text/extract entry point
# --------------------------------------------------------------------------- #


def extract_text(
    data: bytes,
    *,
    name: Optional[str] = None,
    content_type: Optional[str] = None,
    max_chars: int = 500_000,
) -> Dict[str, Any]:
    """Detect the document type and return ``{text, textChars, ...}``."""
    if not data:
        raise ProcessorError("empty_input", "request body contained no file bytes", 400)
    display_name = safe_filename(name)
    kind = detect_kind(data, display_name, content_type)

    if kind == "pdf":
        parsed = extract_pdf(data)
    elif kind == "docx":
        parsed = extract_docx(data)
    else:
        if looks_binary(data):
            raise ProcessorError(
                "unsupported_media_type",
                "the payload looks binary; send text, PDF or DOCX instead",
                415,
            )
        declared = None
        if content_type and "charset=" in content_type.lower():
            declared = content_type.split("charset=", 1)[1].split(";")[0].strip()
        text, encoding, warnings = decode_text(data, declared)
        parsed = {
            "text": _clean_text(text).strip("\n"),
            "format": "text",
            "encoding": encoding,
            "warnings": warnings,
        }

    full_text = parsed.pop("text")
    text, truncated = _truncate(full_text, max_chars)
    result: Dict[str, Any] = {
        "text": text,
        "textChars": len(text),
        "truncated": truncated,
        "format": parsed.pop("format"),
        "words": word_count(text),
        "lines": text.count("\n") + (1 if text else 0),
    }
    if truncated:
        result["textCharsOriginal"] = len(full_text)
    result.update({"document": parsed})
    result["document"]["bytes"] = len(data)
    result["document"]["name"] = display_name
    return result


# --------------------------------------------------------------------------- #
# /v1/table/normalize
# --------------------------------------------------------------------------- #

_DELIMITERS: Tuple[str, ...] = (",", "\t", ";", "|")
_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$")
_GROUPED_NUMBER_RE = re.compile(r"^[+-]?\d{1,3}(?:[,\u00a0\u2009 ]\d{3})+(?:\.\d+)?$")
_NUMERIC_WITH_GROUPING_RE = re.compile(
    r"^[+-]?(?:\d{1,3}(?:[,\u00a0\u2009 ]\d{3})+|\d+)(?:\.\d+)?$"
)
_DATE_FORMATS: Sequence[str] = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%d-%m-%Y",
    "%m-%d-%Y",
    "%Y.%m.%d",
    "%d.%m.%Y",
    "%Y%m%d",
)


def detect_delimiter(sample: str) -> str:
    """Pick the most consistent delimiter among ``,``, TAB, ``;``, ``|``."""
    lines = [line for line in sample.splitlines() if line.strip()][:20]
    if not lines:
        return ","
    best: Optional[Tuple[float, str]] = None
    for candidate in _DELIMITERS:
        counts = [line.count(candidate) for line in lines]
        if max(counts) == 0:
            continue
        nonzero = sum(1 for count in counts if count > 0)
        consistency = nonzero / len(lines)
        score = consistency + (0.05 if candidate == "," else 0.0)
        if best is None or score > best[0]:
            best = (score, candidate)
    return best[1] if best else ","


def _normalize_cell(value: Optional[str]) -> str:
    if value is None:
        return ""
    text = value.replace("\ufeff", "").replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if text.lower() in _NA_TOKENS:
        return ""
    return text


def _canonical_number(value: str) -> str:
    """Drop thousands separators from a numeric cell: ``1,200`` -> ``1200``."""
    text = value.replace("\u00a0", "").replace("\u2009", "").replace(" ", "")
    text = text.replace(",", "")
    if text.startswith("+"):
        text = text[1:]
    return text


def _header_slug(raw: str, index: int) -> str:
    slug = re.sub(r"[^0-9A-Za-z]+", "_", raw.strip()).strip("_").lower()
    slug = re.sub(r"_{2,}", "_", slug)
    if not slug:
        return f"col_{index + 1}"
    if slug[0].isdigit():
        slug = f"c_{slug}"
    return slug[:64]


def _looks_like_data_row(row: Sequence[str]) -> bool:
    """True when a row is data, not a header (all numeric/date/empty cells)."""
    cells = [cell.strip() for cell in row if cell and cell.strip()]
    if not cells:
        return True
    for cell in cells:
        if _INT_RE.match(cell) or _FLOAT_RE.match(cell):
            continue
        if _try_date(cell) is not None:
            continue
        return False
    return True


def _try_date(value: str) -> Optional[_dt.date]:
    text = value.strip()
    if not text or len(text) > 32:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return _dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _is_number(value: str) -> Optional[float]:
    text = value.strip().replace("\u00a0", "")
    if not text:
        return None
    if _FLOAT_RE.match(text):
        try:
            return float(text)
        except ValueError:
            return None
    return None


@dataclass
class _ColumnStats:
    index: int
    name: str
    original_name: str
    values: List[str] = field(default_factory=list)
    numbers_canonicalized: bool = False

    def to_dict(self) -> Dict[str, Any]:
        non_empty = [value for value in self.values if value != ""]
        numbers = [_is_number(value) for value in non_empty]
        numeric_values = [number for number in numbers if number is not None]
        date_values = [_try_date(value) for value in non_empty]
        all_dates = bool(non_empty) and all(date is not None for date in date_values)
        all_int = bool(non_empty) and all(_INT_RE.match(value) for value in non_empty)
        all_numeric = bool(non_empty) and len(numeric_values) == len(non_empty)

        if not non_empty:
            kind = "empty"
        elif all_int:
            kind = "integer"
        elif all_numeric:
            kind = "float"
        elif all_dates:
            kind = "date"
        elif numeric_values and len(numeric_values) * 2 >= len(non_empty):
            kind = "mixed"
        else:
            kind = "text"

        counts: Dict[str, int] = {}
        for value in non_empty:
            counts[value] = counts.get(value, 0) + 1
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]

        stats: Dict[str, Any] = {
            "index": self.index,
            "name": self.name,
            "originalName": self.original_name,
            "type": kind,
            "numbersCanonicalized": self.numbers_canonicalized,
            "count": len(self.values),
            "nonEmpty": len(non_empty),
            "missing": len(self.values) - len(non_empty),
            "missingPct": round(
                100.0 * (len(self.values) - len(non_empty)) / max(1, len(self.values)), 2
            ),
            "unique": len(counts),
            "topValues": [{"value": value, "count": count} for value, count in top],
            "examples": non_empty[:3],
        }
        if numeric_values:
            stats["min"] = _format_number(min(numeric_values))
            stats["max"] = _format_number(max(numeric_values))
            stats["mean"] = _format_number(sum(numeric_values) / len(numeric_values))
            stats["sum"] = _format_number(sum(numeric_values))
        if all_dates:
            parsed_dates = [date for date in date_values if date is not None]
            stats["min"] = min(parsed_dates).isoformat()
            stats["max"] = max(parsed_dates).isoformat()
        return stats


def _format_number(value: float) -> Any:
    if value == int(value) and abs(value) < 10**15:
        return int(value)
    return round(value, 6)


def normalize_table(
    raw: bytes | str,
    *,
    max_rows: int = 5000,
    max_columns: int = 200,
    delimiter: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse, clean and summarize a CSV/TSV table.

    Cleaning rules (deterministic, documented in the README):
      * trim every cell and collapse internal whitespace;
      * common placeholders (``N/A``, ``null``, ``-``, ...) become empty;
      * headers become unique snake_case slugs;
      * fully blank rows are dropped, duplicate rows are dropped;
      * ragged rows are padded to the header width.
    """
    if isinstance(raw, bytes):
        if looks_binary(raw):
            raise ProcessorError(
                "unsupported_media_type",
                "table input must be text (CSV/TSV), but the payload looks binary",
                415,
                hint="Send text/csv or a .csv file, not a spreadsheet/PDF.",
            )
        text, encoding, warnings = decode_text(raw)
    else:
        text, encoding, warnings = raw, "utf-8", []

    text = _clean_text(text).replace("\x00", "")
    if not text.strip():
        raise ProcessorError("empty_input", "no CSV/TSV data found in the body", 400)

    if delimiter is None:
        delimiter = detect_delimiter(text[:200_000])
    elif delimiter not in _DELIMITERS:
        raise ProcessorError(
            "invalid_input",
            f"unsupported delimiter {delimiter!r}",
            400,
            hint="Use one of: comma, TAB (\\t), semicolon, pipe.",
        )

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    parsed_rows: List[List[str]] = []
    try:
        for row in reader:
            parsed_rows.append(row)
    except csv.Error as exc:
        raise ProcessorError("invalid_input", f"CSV parse error: {exc}", 400) from None

    blank_rows = 0
    rows: List[List[str]] = []
    for row in parsed_rows:
        if not any(cell.strip() for cell in row):
            blank_rows += 1
            continue
        rows.append(row)
    if not rows:
        raise ProcessorError("empty_input", "the table has no non-empty rows", 400)

    header_generated = False
    if _looks_like_data_row(rows[0]):
        header_raw = [f"col_{index + 1}" for index in range(len(rows[0]))]
        header_generated = True
        data_rows = rows
    else:
        header_raw = rows[0]
        data_rows = rows[1:]
    if not data_rows:
        raise ProcessorError(
            "invalid_input", "the table has a header but no data rows", 400
        )
    if len(data_rows) > max_rows:
        raise ProcessorError(
            "too_many_rows",
            f"table has {len(data_rows)} data rows but this server accepts at most "
            f"{max_rows} rows per call",
            413,
            hint=f"Split the file into chunks of <= {max_rows} rows. Billing is "
            "per table, not per row: N calls cost more than one call, so keep "
            "the chunks large.",
        )

    width = max(len(row) for row in data_rows)
    width = max(width, len(header_raw))
    if width > max_columns:
        raise ProcessorError(
            "too_many_columns",
            f"table has {width} columns but this server accepts at most {max_columns}",
            413,
        )

    header: List[str] = []
    renamed: Dict[str, str] = {}
    used: Dict[str, int] = {}
    for index in range(width):
        original = header_raw[index] if index < len(header_raw) else ""
        slug = _header_slug(original, index)
        if slug in used:
            used[slug] += 1
            slug = f"{slug}_{used[slug]}"
        else:
            used[slug] = 1
        header.append(slug)
        if original.strip() and original.strip() != slug:
            renamed[original.strip()] = slug

    ragged = 0
    raw_rows: List[List[str]] = []
    for row in data_rows:
        if len(row) != width:
            ragged += 1
        raw_rows.append(
            [_normalize_cell(row[index] if index < len(row) else "") for index in range(width)]
        )

    # Column-level numeric normalization: only strip thousands separators when
    # every non-empty value in the column is numeric-with-grouping, so mixed
    # identifier columns are left untouched.
    numeric_columns: set[int] = set()
    for index in range(width):
        values = [row[index] for row in raw_rows if row[index] != ""]
        if values and all(_NUMERIC_WITH_GROUPING_RE.match(value) for value in values):
            if any(_GROUPED_NUMBER_RE.match(value) for value in values):
                numeric_columns.add(index)

    seen_rows: set[Tuple[str, ...]] = set()
    cleaned_rows: List[List[str]] = []
    duplicates = 0
    for row in raw_rows:
        cells = [
            _canonical_number(row[index]) if index in numeric_columns else row[index]
            for index in range(width)
        ]
        key = tuple(cells)
        if key in seen_rows:
            duplicates += 1
            continue
        seen_rows.add(key)
        cleaned_rows.append(cells)

    columns = [
        _ColumnStats(
            index=index,
            name=header[index],
            original_name=(
                header_raw[index].strip()
                if index < len(header_raw) and header_raw[index].strip()
                else header[index]
            ),
            values=[row[index] for row in cleaned_rows],
            numbers_canonicalized=index in numeric_columns,
        )
        for index in range(width)
    ]

    out = io.StringIO()
    writer = csv.writer(out, delimiter=",", lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(header)
    writer.writerows(cleaned_rows)

    return {
        "csv": out.getvalue(),
        "rows": len(cleaned_rows),
        "columns": width,
        "header": header,
        "headerGenerated": header_generated,
        "renamedHeaders": renamed,
        "delimiterIn": "TAB" if delimiter == "\t" else delimiter,
        "delimiterOut": ",",
        "blankRowsSkipped": blank_rows,
        "duplicatesRemoved": duplicates,
        "raggedRowsPadded": ragged,
        "encoding": encoding,
        "warnings": warnings,
        "stats": [column.to_dict() for column in columns],
    }


# --------------------------------------------------------------------------- #
# /v1/invoice/parse
# --------------------------------------------------------------------------- #

_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "CNY", "₹": "INR"}
_ISO_CURRENCIES = {
    "USD",
    "USDC",
    "EUR",
    "GBP",
    "CHF",
    "AUD",
    "CAD",
    "SGD",
    "HKD",
    "JPY",
    "CNY",
    "RMB",
    "INR",
    "NZD",
    "SEK",
    "NOK",
    "DKK",
    "PLN",
    "BRL",
    "MXN",
    "ZAR",
}
_AMOUNT_TOKEN_RE = re.compile(
    r"(?:(?P<cur1>" + "|".join(sorted(_ISO_CURRENCIES)) + r")\s*)?"
    r"(?:(?P<sym>[$€£¥₹])\s*)?"
    r"(?P<num>\d{1,3}(?:[,\u00a0\u2009 ]?\d{3})+(?:\.\d{1,4})?|\d+(?:\.\d{1,4})?)"
    r"(?:\s*(?P<cur2>" + "|".join(sorted(_ISO_CURRENCIES)) + r"))?",
    re.IGNORECASE,
)
_TOTAL_LABEL_RULES: Sequence[Tuple[re.Pattern[str], float]] = (
    (re.compile(r"\bgrand\s+total\b", re.I), 1.0),
    (re.compile(r"\btotal\s+due\b", re.I), 0.98),
    (re.compile(r"\bamount\s+due\b", re.I), 0.96),
    (re.compile(r"\bbalance\s+due\b", re.I), 0.94),
    (re.compile(r"\btotal\s+amount\b", re.I), 0.92),
    (re.compile(r"\b(?:invoice|order)\s+total\b", re.I), 0.92),
    (re.compile(r"\btotal\b", re.I), 0.8),
    (re.compile(r"\bamount\b", re.I), 0.7),
    (re.compile(r"\bsubtotal\b|\bsub\s+total\b", re.I), 0.55),
    (re.compile(r"(合计|总计|应付|金额)"), 0.9),
)
_DATE_LABEL_RULES: Sequence[Tuple[re.Pattern[str], float]] = (
    (re.compile(r"\binvoice\s+date\b", re.I), 1.0),
    (re.compile(r"\bdate\s+of\s+issue\b", re.I), 1.0),
    (re.compile(r"\bissued\b", re.I), 0.9),
    (re.compile(r"\bdate\b", re.I), 0.8),
    (re.compile(r"\bdue\s+date\b|\bdue\b", re.I), 0.4),
)
_ISO_DATE_RE = re.compile(r"\b(?P<y>(?:19|20)\d{2})-(?P<m>\d{1,2})-(?P<d>\d{1,2})\b")
_SLASH_DATE_RE = re.compile(r"\b(?P<a>\d{1,2})[/.](?P<b>\d{1,2})[/.](?P<y>\d{4})\b")
_MONTH_NAMES = (
    "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|"
    "january|february|march|april|june|july|august|september|october|"
    "november|december"
)
_MONTH_FIRST_RE = re.compile(
    r"\b(?P<mon>" + _MONTH_NAMES + r")[a-z]*\.?\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<y>(?:19|20)\d{2})\b",
    re.I,
)
_DAY_FIRST_RE = re.compile(
    r"\b(?P<d>\d{1,2})(?:st|nd|rd|th)?\s+(?P<mon>" + _MONTH_NAMES + r")[a-z]*\.?,?\s+(?P<y>(?:19|20)\d{2})\b",
    re.I,
)
_VENDOR_LABEL_RE = re.compile(
    r"(?im)^\s*(?:from|vendor|seller|supplier|merchant|biller|issuer|company)\s*[:\-]\s*(?P<value>.+?)\s*$"
)
_INVOICE_NO_RES: Sequence[Tuple[re.Pattern[str], float]] = (
    (
        re.compile(
            r"(?im)\b(?:invoice|inv|bill|receipt|statement)\s*(?:no\.?|num(?:ber)?|#|id)?"
            r"\s*[:#\-]?\s*(?P<value>[A-Z0-9][A-Z0-9._/\-]{2,29})\b"
        ),
        0.9,
    ),
    (
        re.compile(r"(?im)\b(?P<value>(?:INV|BILL|REC)[-_/]?\d[A-Z0-9\-_/]{2,29})\b"),
        0.75,
    ),
)
_HEADING_NOISE_RE = re.compile(
    r"^(?:tax\s+)?(?:invoice|receipt|bill|statement|proforma|quotation|order)$", re.I
)
_ADDRESS_HINT_RE = re.compile(
    r"\b(?:street|st\.|road|rd\.|avenue|ave\.|suite|floor|building|blvd|"
    r"drive|lane|way|p\.?o\.?\s*box|zip|postal|city|province|state)\b",
    re.I,
)
#: Column headings that a document-layout line may contain (e.g. "Description  Amount").
_TABLE_HEADING_WORDS = frozenset(
    {
        "description",
        "amount",
        "amounts",
        "qty",
        "quantity",
        "price",
        "unit",
        "item",
        "items",
        "total",
        "rate",
        "hours",
        "tax",
        "subtotal",
        "code",
        "sku",
        "date",
        "no",
    }
)


def _amount_candidates_in_line(line: str) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for match in _AMOUNT_TOKEN_RE.finditer(line):
        raw = match.group(0).strip()
        if not raw:
            continue
        number_text = match.group("num")
        currency = match.group("cur1") or match.group("cur2")
        symbol = match.group("sym")
        if currency:
            currency = currency.upper()
        elif symbol:
            currency = _CURRENCY_SYMBOLS.get(symbol)
        has_cents = "." in number_text
        has_grouping = bool(re.search(r"[,\u00a0\u2009 ]\d{3}", number_text))
        if not (
            currency
            or has_cents
            or has_grouping
            or re.search(r"(?i)(total|amount|due|sum|balance)", line)
        ):
            continue
        cleaned = re.sub(r"[,\u00a0\u2009 ]", "", number_text)
        try:
            value = float(cleaned)
        except ValueError:
            continue
        if value <= 0:
            continue
        found.append(
            {
                "value": f"{value:.2f}",
                "currency": currency,
                "raw": raw.strip(),
                "hasCents": has_cents,
            }
        )
    return found


def _score_amount_line(line: str) -> float:
    best = 0.0
    for pattern, weight in _TOTAL_LABEL_RULES:
        if pattern.search(line):
            best = max(best, weight)
    return best


def _parse_amount(text: str) -> Dict[str, Any]:
    candidates: List[Dict[str, Any]] = []
    lines = text.splitlines()
    for line in lines:
        label_score = _score_amount_line(line)
        for candidate in _amount_candidates_in_line(line):
            score = label_score
            if label_score == 0.0:
                score = 0.35 if (candidate["currency"] and candidate["hasCents"]) else 0.0
                if score == 0.0 and candidate["hasCents"] and "+" not in line:
                    score = 0.2
            if score <= 0:
                continue
            if not candidate["hasCents"] and label_score < 0.85:
                score *= 0.85
            entry = dict(candidate)
            entry["confidence"] = round(min(0.99, score), 2)
            entry["source"] = "labelled_total" if label_score else "unlabelled_value"
            candidates.append(entry)
    # Global fallback: the largest value with cents anywhere in the document.
    if not candidates:
        for candidate in _amount_candidates_in_line(text):
            entry = dict(candidate)
            entry["confidence"] = 0.25
            entry["source"] = "largest_value_fallback"
            candidates.append(entry)
        if candidates:
            candidates.sort(key=lambda item: float(item["value"]), reverse=True)
            candidates = candidates[:1]

    candidates.sort(key=lambda item: (-item["confidence"], -float(item["value"])))
    if not candidates:
        return {
            "value": None,
            "currency": None,
            "raw": None,
            "confidence": 0.0,
            "source": "none",
            "candidates": [],
        }
    best = candidates[0]
    currency = best["currency"]
    if currency is None:
        for candidate in candidates[1:]:
            if candidate["currency"]:
                currency = candidate["currency"]
                break
    return {
        "value": best["value"],
        "currency": currency,
        "raw": best["raw"],
        "confidence": best["confidence"],
        "source": best["source"],
        "candidates": candidates[:5],
    }


_MONTH_LOOKUP = {
    name: index
    for index, name in enumerate(
        (
            "jan",
            "feb",
            "mar",
            "apr",
            "may",
            "jun",
            "jul",
            "aug",
            "sep",
            "oct",
            "nov",
            "dec",
        ),
        start=1,
    )
}


def _month_number(token: str) -> int:
    lowered = token.lower()[:3]
    return _MONTH_LOOKUP.get(lowered, 0)


def _safe_date(year: int, month: int, day: int) -> Optional[_dt.date]:
    try:
        return _dt.date(year, month, day)
    except ValueError:
        return None


def _find_dates(line: str) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []

    for match in _ISO_DATE_RE.finditer(line):
        date = _safe_date(int(match.group("y")), int(match.group("m")), int(match.group("d")))
        if date:
            found.append({"date": date, "raw": match.group(0), "ambiguous": False})

    for match in _SLASH_DATE_RE.finditer(line):
        first, second = int(match.group("a")), int(match.group("b"))
        year = int(match.group("y"))
        if first > 12 and second <= 12:
            date = _safe_date(year, second, first)
            ambiguous = False
        elif second > 12 and first <= 12:
            date = _safe_date(year, first, second)
            ambiguous = False
        else:
            # Genuinely ambiguous (e.g. 05/12/2026). Default to US MM/DD and
            # report the alternative so the caller is not misled.
            date = _safe_date(year, first, second)
            alternative = _safe_date(year, second, first)
            ambiguous = True
        if date:
            found.append(
                {
                    "date": date,
                    "raw": match.group(0),
                    "ambiguous": ambiguous,
                    "alternative": alternative if ambiguous else None,
                }
            )

    for match in _MONTH_FIRST_RE.finditer(line):
        month = _month_number(match.group("mon"))
        date = _safe_date(int(match.group("y")), month, int(match.group("d")))
        if date:
            found.append({"date": date, "raw": match.group(0), "ambiguous": False})

    for match in _DAY_FIRST_RE.finditer(line):
        month = _month_number(match.group("mon"))
        date = _safe_date(int(match.group("y")), month, int(match.group("d")))
        if date:
            found.append({"date": date, "raw": match.group(0), "ambiguous": False})
    return found


def _parse_date(text: str) -> Dict[str, Any]:
    best: Optional[Dict[str, Any]] = None
    for line in text.splitlines():
        label_score = 0.0
        for pattern, weight in _DATE_LABEL_RULES:
            if pattern.search(line):
                label_score = max(label_score, weight)
        dates = _find_dates(line)
        if not dates:
            continue
        for entry in dates:
            score = label_score if label_score else 0.5
            if entry["ambiguous"]:
                score *= 0.85
            candidate = {
                "iso": entry["date"].isoformat(),
                "raw": entry["raw"],
                "confidence": round(min(0.99, score), 2),
                "ambiguous": entry["ambiguous"],
                "alternative": (
                    entry["alternative"].isoformat() if entry.get("alternative") else None
                ),
                "source": "labelled_date" if label_score else "unlabelled_date",
            }
            if best is None or candidate["confidence"] > best["confidence"]:
                best = candidate
    if best is None:
        return {
            "iso": None,
            "raw": None,
            "confidence": 0.0,
            "ambiguous": False,
            "alternative": None,
            "source": "none",
        }
    return best


def _parse_vendor(text: str) -> Dict[str, Any]:
    labelled = _VENDOR_LABEL_RE.search(text)
    if labelled:
        value = labelled.group("value").strip().strip(",;")
        if 2 <= len(value) <= 120 and not re.search(r"[$€£¥]", value):
            return {
                "value": value,
                "confidence": 0.9,
                "source": "vendor_label",
                "candidates": [],
            }

    candidates: List[str] = []
    seen_bill_to = False
    for raw_line in text.splitlines()[:40]:
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        if re.search(r"\b(bill|ship|sold)\s+to\b|\bcustomer\b", lowered):
            seen_bill_to = True
            continue
        if _HEADING_NOISE_RE.match(line):
            continue
        if _AMOUNT_TOKEN_RE.search(line) or _find_dates(line):
            continue
        if re.search(r"\b(?:invoice|receipt|bill|statement)\b", lowered):
            continue
        if _ADDRESS_HINT_RE.search(line):
            continue
        if re.search(r"\s{3,}", line) and len(line.split()) <= 5:
            # Document table heading such as "Description        Amount".
            continue
        words = [word.strip(".,:;()") for word in lowered.split()]
        if words and sum(1 for word in words if word in _TABLE_HEADING_WORDS) * 2 >= len(words):
            continue
        letters = sum(1 for char in line if char.isalpha())
        if letters < 2 or letters < len(line) * 0.4:
            continue
        if len(line) > 90 or len(line.split()) > 10:
            continue
        candidates.append(line)
    if not candidates:
        return {
            "value": None,
            "confidence": 0.0,
            "source": "none",
            "candidates": [],
        }
    confidence = 0.6 if not seen_bill_to else 0.45
    return {
        "value": candidates[0],
        "confidence": confidence,
        "source": "first_line_heuristic",
        "candidates": candidates[:3],
    }


def _parse_invoice_number(text: str) -> Dict[str, Any]:
    for pattern, confidence in _INVOICE_NO_RES:
        for match in pattern.finditer(text):
            value = match.group("value").strip(" .,;:-")
            lowered = value.lower()
            if lowered in {"no", "number", "num", "id", "invoice", "bill", "date"}:
                continue
            if not any(char.isdigit() for char in value):
                continue
            if len(value) < 3:
                continue
            return {
                "value": value,
                "confidence": confidence,
                "source": "pattern",
            }
    return {"value": None, "confidence": 0.0, "source": "none"}


def parse_invoice(text: str, *, max_chars: int = 200_000) -> Dict[str, Any]:
    """Extract amount / date / vendor / invoice number with rule-based parsing."""
    if text is None:
        raise ProcessorError("empty_input", "no text provided", 400)
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text, truncated = _truncate(_clean_text(text), max_chars)
    if not text.strip():
        raise ProcessorError(
            "empty_input",
            "the invoice text is empty",
            400,
            hint="POST the invoice as plain text, or use POST /v1/text/extract first.",
        )

    amount = _parse_amount(text)
    date = _parse_date(text)
    vendor = _parse_vendor(text)
    number = _parse_invoice_number(text)
    currency = amount.get("currency")

    warnings: List[str] = []
    if truncated:
        warnings.append(f"input truncated to {max_chars} characters")
    if amount["value"] is None:
        warnings.append("no monetary amount detected; send a clearer text invoice")
    elif amount["confidence"] < 0.5:
        warnings.append(
            "amount chosen without a 'total' label; verify against amount.candidates"
        )
    if date["ambiguous"]:
        warnings.append(
            f"date {date['raw']!r} is ambiguous; also possible: {date['alternative']}"
        )
    if vendor["confidence"] < 0.6:
        warnings.append("vendor guessed from the first text line; verify value")
    if currency is None and amount["value"] is not None:
        warnings.append("currency not stated in the document")

    return {
        "amount": amount,
        "date": date,
        "vendor": vendor,
        "invoiceNumber": number,
        "currency": {
            "code": currency,
            "confidence": amount["confidence"] if currency else 0.0,
        },
        "warnings": warnings,
        "textChars": len(text),
        "truncated": truncated,
    }


__all__ = [
    "PDF_HINT",
    "ProcessorError",
    "decode_text",
    "detect_delimiter",
    "detect_kind",
    "extract_docx",
    "extract_pdf",
    "extract_text",
    "looks_binary",
    "normalize_table",
    "parse_invoice",
    "safe_filename",
    "word_count",
]
