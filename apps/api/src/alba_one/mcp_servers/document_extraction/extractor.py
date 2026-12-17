"""Real on-premise document extraction (Step 7).

Extracts text/tables from PDF, XLSX, DOCX, TXT/MD/CSV and images, either
from base64 content supplied by the caller or from a local path confined to
the ``DOCUMENT_EXTRACTION_ROOT`` directory (path traversal, including via
symlinks, is blocked). No network access is performed: ``http(s)://`` URIs
are rejected.

Optional libraries are imported lazily so a missing dependency produces a
clear error naming the package instead of an import-time failure:

- PDF: ``pypdf`` (required for PDF; clear error if absent)
- XLSX: ``openpyxl`` (required for XLSX; clear error if absent)
- DOCX: ``python-docx`` if installed, else a stdlib zip/XML fallback
- Images: ``Pillow`` for metadata; OCR only if ``pytesseract`` (and its
  tesseract binary) is available, otherwise labelled ``ocr_unavailable``

Env:
- ``DOCUMENT_EXTRACTION_ROOT``: allowed root for local-path extraction.
- ``DOCUMENT_EXTRACTION_MAX_BYTES``: size cap (default 25 MiB).
"""

from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import io
import os
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree

DEFAULT_MAX_BYTES = 25 * 1024 * 1024
_TEXT_FORMATS = {"txt", "md", "markdown", "csv"}
_IMAGE_FORMATS = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff"}
_SUPPORTED = {"pdf", "xlsx", "docx"} | _TEXT_FORMATS | _IMAGE_FORMATS
_FORMAT_ALIASES = {"markdown": "md", "jpeg": "jpg", "tif": "tiff"}


class DocumentExtractionError(ValueError):
    """Extraction failed (bad input, missing library, unreadable document)."""


class PathTraversalError(DocumentExtractionError, PermissionError):
    """Requested local path escapes ``DOCUMENT_EXTRACTION_ROOT``."""


class UnsupportedFormatError(DocumentExtractionError):
    """Document format is not supported or could not be determined."""


def _normalise_format(raw: str | None) -> str | None:
    if not raw:
        return None
    fmt = raw.strip().lower().lstrip(".")
    fmt = _FORMAT_ALIASES.get(fmt, fmt)
    return fmt or None


def _sniff_format(data: bytes) -> str | None:
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(b"\x89PNG"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    # ZIP containers (docx/xlsx) are ambiguous from magic bytes alone.
    return None


def _max_bytes() -> int:
    raw = os.environ.get("DOCUMENT_EXTRACTION_MAX_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise DocumentExtractionError(
            "DOCUMENT_EXTRACTION_MAX_BYTES must be an integer number of bytes."
        ) from exc
    if value <= 0:
        raise DocumentExtractionError("DOCUMENT_EXTRACTION_MAX_BYTES must be positive.")
    return value


def _read_local_path(uri: str) -> tuple[bytes, str]:
    """Read ``uri`` as a local path confined to DOCUMENT_EXTRACTION_ROOT."""
    parsed = urlparse(uri)
    if parsed.scheme in {"http", "https", "ftp", "s3", "gs"}:
        raise DocumentExtractionError(
            f"Remote URI scheme '{parsed.scheme}' is not supported; supply "
            "content_base64 or a local path under DOCUMENT_EXTRACTION_ROOT."
        )
    root_raw = os.environ.get("DOCUMENT_EXTRACTION_ROOT", "").strip()
    if not root_raw:
        raise DocumentExtractionError(
            "DOCUMENT_EXTRACTION_ROOT is not set; local-path extraction is "
            "disabled. Set it to the allowed document root or supply content_base64."
        )
    root = Path(root_raw).expanduser().resolve()
    path_text = unquote(parsed.path) if parsed.scheme == "file" else uri
    candidate = Path(path_text).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    # resolve() collapses .. and follows symlinks, so escapes are caught here.
    resolved = candidate.resolve()
    if resolved != root and not resolved.is_relative_to(root):
        raise PathTraversalError(
            "Path traversal blocked: requested document is outside DOCUMENT_EXTRACTION_ROOT."
        )
    if not resolved.is_file():
        raise DocumentExtractionError(f"Document not found under allowed root: {uri}")
    return resolved.read_bytes(), str(resolved.relative_to(root))


def _load_bytes(uri: str, content_base64: str | None) -> tuple[bytes, dict[str, Any]]:
    if content_base64 is not None:
        try:
            data = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise DocumentExtractionError("content_base64 is not valid base64.") from exc
        provenance: dict[str, Any] = {"source": "base64", "uri": uri}
    else:
        data, rel = _read_local_path(uri)
        provenance = {"source": "local_path", "uri": uri, "relative_path": rel}
    if len(data) > _max_bytes():
        raise DocumentExtractionError(
            f"Document exceeds DOCUMENT_EXTRACTION_MAX_BYTES ({_max_bytes()} bytes)."
        )
    if not data:
        raise DocumentExtractionError("Document is empty.")
    provenance["size_bytes"] = len(data)
    provenance["sha256"] = hashlib.sha256(data).hexdigest()
    return data, provenance


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _extract_pdf(data: bytes) -> tuple[str, list[Any], dict[str, Any], str]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise DocumentExtractionError(
            "PDF extraction requires the 'pypdf' package, which is not installed."
        ) from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "") for page in reader.pages]
    except Exception as exc:  # pypdf raises assorted parse errors
        raise DocumentExtractionError(f"Could not parse PDF: {exc}") from exc
    meta = {str(k): str(v) for k, v in (reader.metadata or {}).items() if v is not None}
    metadata = {"page_count": len(pages), "pdf_metadata": meta}
    return "\n\n".join(pages).strip(), [], metadata, "pypdf"


def _extract_xlsx(data: bytes) -> tuple[str, list[Any], dict[str, Any], str]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise DocumentExtractionError(
            "XLSX extraction requires the 'openpyxl' package, which is not installed."
        ) from exc
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise DocumentExtractionError(f"Could not parse XLSX: {exc}") from exc
    tables: list[Any] = []
    text_parts: list[str] = []
    for sheet in workbook.worksheets:
        rows = [[_jsonable(cell) for cell in row] for row in sheet.iter_rows(values_only=True)]
        while rows and all(cell is None for cell in rows[-1]):
            rows.pop()
        tables.append({"sheet": sheet.title, "rows": rows})
        text_parts.append(
            "\n".join("\t".join("" if c is None else str(c) for c in row) for row in rows)
        )
    workbook.close()
    metadata = {"sheet_names": [t["sheet"] for t in tables]}
    return "\n\n".join(p for p in text_parts if p).strip(), tables, metadata, "openpyxl"


def _extract_docx_fallback(data: bytes) -> tuple[str, list[Any], dict[str, Any], str]:
    """Stdlib zip/XML DOCX extraction used when python-docx is unavailable."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            xml = archive.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise DocumentExtractionError(f"Could not parse DOCX: {exc}") from exc
    root = ElementTree.fromstring(xml)

    def para_text(para: ElementTree.Element) -> str:
        return "".join(node.text or "" for node in para.iter(f"{{{ns['w']}}}t"))

    tables: list[Any] = []
    for tbl in root.iter(f"{{{ns['w']}}}tbl"):
        rows = [
            [para_text(cell) for cell in tr.findall("w:tc", ns)] for tr in tbl.findall("w:tr", ns)
        ]
        tables.append({"rows": rows})
    body = root.find("w:body", ns)
    paragraphs = [para_text(p) for p in body.findall("w:p", ns)] if body is not None else []
    text = "\n".join(p for p in paragraphs if p.strip())
    metadata = {"paragraph_count": len(paragraphs)}
    return text, tables, metadata, "zip_xml_fallback"


def _extract_docx(data: bytes) -> tuple[str, list[Any], dict[str, Any], str]:
    try:
        import docx
    except ImportError:
        return _extract_docx_fallback(data)
    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:
        raise DocumentExtractionError(f"Could not parse DOCX: {exc}") from exc
    paragraphs = [p.text for p in document.paragraphs]
    tables = [
        {"rows": [[cell.text for cell in row.cells] for row in table.rows]}
        for table in document.tables
    ]
    text = "\n".join(p for p in paragraphs if p.strip())
    metadata = {"paragraph_count": len(paragraphs)}
    return text, tables, metadata, "python-docx"


def _extract_text(data: bytes, fmt: str) -> tuple[str, list[Any], dict[str, Any], str]:
    text = data.decode("utf-8", errors="replace")
    tables: list[Any] = []
    if fmt == "csv":
        rows = list(csv.reader(io.StringIO(text)))
        tables = [{"rows": rows}]
    metadata = {"encoding": "utf-8", "line_count": len(text.splitlines())}
    return text.strip(), tables, metadata, "stdlib_text"


def _extract_image(data: bytes, fmt: str) -> tuple[str, list[Any], dict[str, Any], str]:
    try:
        from PIL import Image
    except ImportError as exc:
        raise DocumentExtractionError(
            "Image extraction requires the 'Pillow' package, which is not installed."
        ) from exc
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            metadata: dict[str, Any] = {
                "image_format": image.format,
                "width": image.width,
                "height": image.height,
                "mode": image.mode,
                "info_keys": sorted(str(k) for k in image.info),
            }
            text = ""
            try:
                import pytesseract
            except ImportError:
                metadata["ocr_status"] = "ocr_unavailable"
                metadata["ocr_reason"] = "pytesseract is not installed"
            else:
                try:
                    text = pytesseract.image_to_string(image).strip()
                    metadata["ocr_status"] = "ocr_completed"
                except Exception as exc:  # e.g. tesseract binary missing
                    metadata["ocr_status"] = "ocr_unavailable"
                    metadata["ocr_reason"] = f"OCR engine unavailable: {exc}"
    except DocumentExtractionError:
        raise
    except Exception as exc:
        raise DocumentExtractionError(f"Could not parse image ({fmt}): {exc}") from exc
    return text, [], metadata, "pillow"


def extract_document(
    uri: str,
    *,
    content_base64: str | None = None,
    format_hint: str | None = None,
) -> dict[str, Any]:
    """Extract text/tables from a document.

    ``uri`` is a filename/label when ``content_base64`` is given, otherwise a
    local path (absolute, relative to ``DOCUMENT_EXTRACTION_ROOT``, or a
    ``file://`` URI) confined to that root. Returns a dict with keys
    ``format``, ``extracted_text``, ``tables_extracted``, ``tables``,
    ``metadata`` and ``provenance`` (preserving the existing handler keys
    ``format``/``extracted_text``/``tables_extracted``).
    """
    if not uri or not str(uri).strip():
        raise DocumentExtractionError("uri must be a non-empty string.")
    uri = str(uri)
    data, provenance = _load_bytes(uri, content_base64)
    fmt = _normalise_format(format_hint)
    if fmt is None:
        suffix = Path(urlparse(uri).path).suffix
        fmt = _normalise_format(suffix) or _sniff_format(data)
    if fmt is None or fmt not in _SUPPORTED:
        raise UnsupportedFormatError(
            f"Unsupported or undetermined document format for '{uri}'"
            + (f" (hint: {format_hint})" if format_hint else "")
            + f"; supported: {', '.join(sorted(_SUPPORTED))}. "
            "Pass format_hint for base64 content without a filename extension."
        )
    if fmt == "pdf":
        text, tables, metadata, extractor = _extract_pdf(data)
    elif fmt == "xlsx":
        text, tables, metadata, extractor = _extract_xlsx(data)
    elif fmt == "docx":
        text, tables, metadata, extractor = _extract_docx(data)
    elif fmt in _IMAGE_FORMATS:
        text, tables, metadata, extractor = _extract_image(data, fmt)
    else:
        text, tables, metadata, extractor = _extract_text(data, fmt)
    provenance["extractor"] = extractor
    return {
        "format": fmt,
        "extracted_text": text,
        "tables_extracted": len(tables),
        "tables": tables,
        "metadata": metadata,
        "provenance": provenance,
    }
