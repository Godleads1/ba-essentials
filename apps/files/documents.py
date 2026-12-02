"""Remove the names hidden inside Word, Excel and PDF files before clients get them.

Office files and PDFs record who wrote and last edited them (File → Properties), plus the
names on comments and tracked changes. A specialist's real name in a delivered file would
let a client find and hire them outside B & A, so files uploaded by staff are cleaned here:

- .docx / .xlsx: author, last-modified-by, company and manager are removed from the
  document properties; custom properties are dropped; names on comments, tracked changes
  and the list of people in the file become "B & A Essentials".
- .pdf: the document information (author, creator, producer, subject, keywords) and the
  XMP metadata are removed.

The document content itself is never changed. If a file can't be cleaned (damaged or
unusual), the original is kept and the caller is told, so a reviewer can check it.
"""
from __future__ import annotations

import io
import logging
import re
import zipfile

logger = logging.getLogger("ba.files")

TEAM_NAME = "B & A Essentials"
OFFICE_EXTENSIONS = {".docx", ".xlsx"}
DOCUMENT_EXTENSIONS = OFFICE_EXTENSIONS | {".pdf"}

# Document properties that carry people's names (docProps/core.xml and docProps/app.xml).
_CORE_PEOPLE = re.compile(
    rb"<(dc:creator|cp:lastModifiedBy)(\s[^>]*)?>.*?</\1>|<(dc:creator|cp:lastModifiedBy)(\s[^>]*)?/>", re.DOTALL)
_APP_PEOPLE = re.compile(rb"<(Company|Manager)(\s[^>]*)?>.*?</\1>|<(Company|Manager)(\s[^>]*)?/>", re.DOTALL)
# Names on comments, tracked changes and the people list. Each pattern is applied only to the
# parts where it means a person (Excel tables also have a displayName, which must not change).
_WORD_PEOPLE = re.compile(rb'(\s(?:w:author|w15:author|w:initials|w15:userId|w15:providerId)=)("[^"]*"|\'[^\']*\')')
_EXCEL_PERSONS = re.compile(rb'(\s(?:displayName|userId|providerId)=)("[^"]*"|\'[^\']*\')')
_EXCEL_AUTHORS = re.compile(rb"<author>[^<]*</author>")


class CleaningFailed(Exception):
    pass


def _team() -> bytes:
    return TEAM_NAME.replace("&", "&amp;").encode()


def _replacement(match: re.Match) -> bytes:
    name = match.group(1).strip().rstrip(b"=")
    if name.endswith(b"initials"):
        value = b"BA"
    elif name.endswith((b"userId", b"providerId")):
        value = b"None"
    else:
        value = _team()
    return match.group(1) + b'"' + value + b'"'


def _clean_part(name: str, data: bytes) -> bytes:
    if name == "docProps/core.xml":
        return _CORE_PEOPLE.sub(b"", data)
    if name == "docProps/app.xml":
        return _APP_PEOPLE.sub(b"", data)
    if name.startswith("word/") and name.endswith(".xml"):
        return _WORD_PEOPLE.sub(_replacement, data)
    if name.startswith("xl/persons/") and name.endswith(".xml"):
        return _EXCEL_PERSONS.sub(_replacement, data)
    if name.startswith("xl/comments") and name.endswith(".xml"):
        return _EXCEL_AUTHORS.sub(b"<author>" + _team() + b"</author>", data)
    return data


def _clean_office(data: bytes) -> bytes:
    try:
        source = zipfile.ZipFile(io.BytesIO(data))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
            for item in source.infolist():
                if item.filename == "docProps/custom.xml":
                    continue  # custom properties can hold anything, including names
                body = _clean_part(item.filename, source.read(item.filename))
                info = zipfile.ZipInfo(item.filename, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_STORED if item.filename == "mimetype" else zipfile.ZIP_DEFLATED
                info.external_attr = item.external_attr
                target.writestr(info, body)
        cleaned = out.getvalue()
        # The custom-properties part must not be referenced once it's gone.
        return _drop_custom_reference(cleaned) if "docProps/custom.xml" in source.namelist() else cleaned
    except (zipfile.BadZipFile, KeyError, OSError, ValueError) as exc:
        raise CleaningFailed(str(exc)) from exc


def _drop_custom_reference(data: bytes) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            body = source.read(item.filename)
            if item.filename == "_rels/.rels":
                body = re.sub(rb"<Relationship[^>]*docProps/custom\.xml[^>]*/>", b"", body)
            if item.filename == "[Content_Types].xml":
                body = re.sub(rb"<Override[^>]*/docProps/custom\.xml[^>]*/>", b"", body)
            target.writestr(item, body)
    return out.getvalue()


def _clean_pdf(data: bytes) -> bytes:
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import NameObject

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise CleaningFailed("encrypted PDF")
        writer = PdfWriter(clone_from=reader)
        writer.metadata = None  # the document information dictionary
        root = writer._root_object
        if NameObject("/Metadata") in root:
            del root[NameObject("/Metadata")]  # XMP metadata
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except CleaningFailed:
        raise
    except Exception as exc:  # pypdf raises many types for damaged files
        raise CleaningFailed(type(exc).__name__) from exc


def strip_document_metadata(data: bytes, extension: str) -> tuple[bytes, bool]:
    """Return (cleaned bytes, True), or (the original bytes, False) if it couldn't be cleaned."""
    extension = extension.lower()
    if extension not in DOCUMENT_EXTENSIONS:
        return data, True
    try:
        cleaned = _clean_pdf(data) if extension == ".pdf" else _clean_office(data)
    except CleaningFailed as exc:
        logger.warning("document_metadata_not_removed extension=%s reason=%s", extension, exc)
        return data, False
    return cleaned, True
