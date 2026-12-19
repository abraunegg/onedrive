"""Deterministic, genuine document fixtures for extension-sensitive Graph tests.

The visible payload and revision are validated independently of server-added
metadata. Raw hashes are also recorded by the caller; TXT must remain byte-exact.
ASPX contains only static markup and a page directive, never executable code.
"""
from __future__ import annotations

import base64
import hashlib
import random
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from framework.docx import DOCUMENT_MEMBER, validate_docx, _rewrite_docx_member
from framework.pdf import create_random_pdf, mutate_pdf_revision, validate_pdf
from framework.xlsx import create_random_xlsx, mutate_xlsx_revision, validate_xlsx

from framework.image import (create_random_png, create_random_jpeg, validate_png,
                             validate_jpeg, mutate_png_revision, mutate_jpeg_revision)

REVISION_0 = "E2E-DOCUMENT-REVISION-0000"
REVISION_1 = "E2E-DOCUMENT-REVISION-0001"
MARKUP_TYPES = {"html", "htm", "aspx"}
DOCUMENT_TYPES = ("txt", "html", "htm", "aspx", "docx", "pdf", "xlsx", "png", "jpeg")
SMALL = 1024
LARGE = 6 * 1024 * 1024
MULTI = 22 * 1024 * 1024
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _payload(seed: str, target: int) -> list[str]:
    # Visible, XML/HTML-safe pseudo-random content. Use short lines so Word's
    # text runs and markup paragraphs remain structurally ordinary.
    rng = random.Random(seed)
    return [base64.b64encode(rng.randbytes(3072)).decode("ascii")
            for _ in range(max(1, (target + 4095) // 4096))]


def create_document(path: Path, kind: str, seed: str, target: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind in ("png", "jpeg"):
        side = (256 if target == SMALL else 1450 if target == LARGE else 2800) if kind == "png" else (256 if target == SMALL else 2500 if target == LARGE else 4900)
        generator = create_random_png if kind == "png" else create_random_jpeg
        generator(path, seed, revision=REVISION_0, width=side, height=side)
        return
    if kind == "pdf":
        side = 256 if target == SMALL else 2600 if target == LARGE else 4900
        create_random_pdf(path, seed, revision=REVISION_0, image_width=side, image_height=side)
        return
    if kind == "xlsx":
        rows = 32 if target == SMALL else 300 if target == LARGE else 1100
        create_random_xlsx(path, seed, revision=REVISION_0, payload_rows=rows)
        return
    if kind not in DOCUMENT_TYPES:
        raise ValueError(f"Unsupported document type: {kind}")
    # ZIP compression reduces base64 payload to roughly 76%; compensate for
    # DOCX to remain above the selected real transfer threshold.
    payload = _payload(seed, target * 27 // 20 if kind == "docx" else target)
    parts = [REVISION_0, *payload]
    if kind == "txt":
        path.write_text("\n".join(parts) + "\n", encoding="utf-8")
    elif kind in MARKUP_TYPES:
        prefix = '<%@ Page Language="C#" %>\n' if kind == "aspx" else ""
        path.write_text(prefix + '<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
                        '<title>OneDrive E2E report</title></head><body>\n'
                        + "\n".join(f"<p>{part}</p>" for part in parts)
                        + "\n</body></html>\n", encoding="utf-8")
    else:
        # Minimal valid OOXML package with genuine visible document content.
        content_types = '''<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>'''
        relationships = '''<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>'''
        core = (b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                b'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                b'xmlns:dcterms="http://purl.org/dc/terms/" '
                b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                b'<dc:title>OneDrive E2E document</dc:title><dc:creator>OneDrive E2E Harness</dc:creator>'
                b'<dcterms:created xsi:type="dcterms:W3CDTF">2020-01-01T00:00:00Z</dcterms:created>'
                b'<dcterms:modified xsi:type="dcterms:W3CDTF">2020-01-01T00:00:00Z</dcterms:modified>'
                b'</cp:coreProperties>')
        app = (b'<?xml version="1.0" encoding="UTF-8"?>'
               b'<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
               b'<Application>OneDrive E2E Harness</Application></Properties>')
        document = ('<?xml version="1.0" encoding="UTF-8"?>'
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                    + "".join(f"<w:p><w:r><w:t>{part}</w:t></w:r></w:p>" for part in parts)
                    + '</w:body></w:document>')
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", content_types)
            archive.writestr("_rels/.rels", relationships)
            archive.writestr(DOCUMENT_MEMBER, document)
            archive.writestr("docProps/core.xml", core)
            archive.writestr("docProps/app.xml", app)


class _BodyText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_body = False
        self.seen_body = False
        self.closed_body = False
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.in_body = self.seen_body = True

    def handle_endtag(self, tag):
        if tag == "body":
            self.in_body = False
            self.closed_body = True

    def handle_data(self, data):
        if self.in_body:
            self.parts.append(data)


def logical_fingerprint(path: Path, kind: str, revision: str) -> str:
    """Return a logical payload digest, rejecting missing or stale revisions.

    HTML metadata in the head is not user-visible body content. DOCX XML
    property/ZIP changes are tolerated, but all visible paragraph text must match.
    Existing PDF/XLSX validators retain their established logical contract.
    """
    if kind in ("png", "jpeg"):
        validator = validate_png if kind == "png" else validate_jpeg
        error = validator(path, revision)
        if error:
            raise ValueError(error)
        return sha256(path)
    if kind == "pdf":
        error = validate_pdf(path, revision)
        if error:
            raise ValueError(error)
        return sha256(path)
    if kind == "xlsx":
        error = validate_xlsx(path, revision)
        if error:
            raise ValueError(error)
        # Worksheet content, not ZIP metadata. Normalize XML serialization via
        # reading cell texts; existing validator checks required structure.
        with zipfile.ZipFile(path) as archive:
            sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        text = "\n".join("".join(cell.itertext()).strip() for cell in sheet.iter()
                         if cell.tag.endswith("}c"))
    elif kind == "docx":
        error = validate_docx(path, required_marker=revision)
        if error:
            raise ValueError(error)
        with zipfile.ZipFile(path) as archive:
            body = ET.fromstring(archive.read(DOCUMENT_MEMBER)).find(W + "body")
        if body is None:
            raise ValueError("DOCX missing body")
        text = "\n".join("".join(node.text or "" for node in para.iter(W + "t"))
                         for para in body.iter(W + "p"))
    elif kind in MARKUP_TYPES:
        parser = _BodyText()
        parser.feed(path.read_text(encoding="utf-8-sig"))
        parser.close()
        if not parser.seen_body or not parser.closed_body:
            raise ValueError("Markup document missing complete body")
        text = "".join(parser.parts)
    else:
        text = path.read_text(encoding="utf-8")
    other = REVISION_1 if revision == REVISION_0 else REVISION_0
    if text.count(revision) != 1 or other in text:
        raise ValueError(f"Missing, duplicate or stale revision in {path.name}")
    if kind == "txt":
        return sha256(path)
    # Ignore formatting whitespace, not any visible payload characters.
    return hashlib.sha256("".join(text.split()).encode("utf-8")).hexdigest()


def mutate_document(path: Path, kind: str) -> None:
    """Modify the actual Microsoft-settled file, retaining enrichment metadata."""
    if kind == "png":
        mutate_png_revision(path, REVISION_0, REVISION_1)
    elif kind == "jpeg":
        mutate_jpeg_revision(path, REVISION_0, REVISION_1)
    elif kind == "pdf":
        mutate_pdf_revision(path, REVISION_0, REVISION_1)
    elif kind == "xlsx":
        mutate_xlsx_revision(path, REVISION_0, REVISION_1)
    else:
        if kind == "docx":
            with zipfile.ZipFile(path) as archive:
                data = archive.read(DOCUMENT_MEMBER)
        else:
            data = path.read_bytes()
        old, new = REVISION_0.encode(), REVISION_1.encode()
        if data.count(old) != 1 or new in data:
            raise ValueError(f"Expected one original revision marker in {path.name}")
        updated = data.replace(old, new, 1)
        if kind == "docx":
            _rewrite_docx_member(path, DOCUMENT_MEMBER, updated)
        else:
            path.write_bytes(updated)
