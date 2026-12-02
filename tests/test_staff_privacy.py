"""Clients don't learn which staff member did the work (so business stays with B & A).

- delivered Word, Excel and PDF files lose the hidden author names;
- the account manager is shown by role, never by name;
- the client's data download names staff as "B & A team";
- staff pages never show a client's email address in place of a name.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from pypdf import PdfReader, PdfWriter

from apps.communications import services as messaging
from apps.files.documents import strip_document_metadata
from apps.files.models import FilePurpose
from apps.files.services import store_upload

from .conftest import login_client, make_user

pytestmark = pytest.mark.django_db

STAFF_NAME = "Ada Specialist"


# ---------- building synthetic files ----------

def _docx(*, custom=True) -> bytes:
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/docProps/core.xml" ContentType="x"/>'
            + ('<Override PartName="/docProps/custom.xml" ContentType="y"/>' if custom else "") + "</Types>"),
        "_rels/.rels": (
            '<?xml version="1.0"?><Relationships xmlns="r"><Relationship Id="rId1" Target="docProps/core.xml"/>'
            + ('<Relationship Id="rId2" Target="docProps/custom.xml"/>' if custom else "") + "</Relationships>"),
        "docProps/core.xml": (
            f'<cp:coreProperties xmlns:cp="c" xmlns:dc="d"><dc:title>Lease review</dc:title>'
            f"<dc:creator>{STAFF_NAME}</dc:creator><cp:lastModifiedBy>{STAFF_NAME}</cp:lastModifiedBy>"
            "</cp:coreProperties>"),
        "docProps/app.xml": "<Properties><Company>Ada Legal Ltd</Company><Manager>Ada</Manager><Pages>1</Pages></Properties>",
        "word/document.xml": (
            '<w:document xmlns:w="w"><w:body><w:p><w:r><w:t>Clause 4 is fine.</w:t></w:r></w:p>'
            f'<w:ins w:id="1" w:author="{STAFF_NAME}" w:date="2026-12-01T10:00:00Z"><w:r><w:t>Added</w:t></w:r></w:ins>'
            "</w:body></w:document>"),
        "word/comments.xml": (
            f'<w:comments xmlns:w="w"><w:comment w:id="0" w:author="{STAFF_NAME}" w:initials="AS">'
            "<w:p><w:r><w:t>Check this</w:t></w:r></w:p></w:comment></w:comments>"),
        "word/people.xml": (
            f'<w15:people xmlns:w15="x"><w15:person w15:author="{STAFF_NAME}">'
            f'<w15:presenceInfo w15:providerId="AD" w15:userId="ada@example.test"/></w15:person></w15:people>'),
    }
    if custom:
        parts["docProps/custom.xml"] = f"<Properties><property name='Owner'><vt:lpwstr>{STAFF_NAME}</vt:lpwstr></property></Properties>"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return out.getvalue()


def _xlsx() -> bytes:
    parts = {
        "[Content_Types].xml": "<Types/>",
        "docProps/core.xml": f'<cp:coreProperties xmlns:cp="c" xmlns:dc="d"><dc:creator>{STAFF_NAME}</dc:creator></cp:coreProperties>',
        "xl/tables/table1.xml": '<table id="1" name="Budget" displayName="Budget" ref="A1:B3"/>',
        "xl/persons/person.xml": f'<personList><person displayName="{STAFF_NAME}" id="{{1}}" userId="ada@example.test" providerId="AD"/></personList>',
        "xl/comments1.xml": f"<comments><authors><author>{STAFF_NAME}</author></authors></comments>",
        "xl/worksheets/sheet1.xml": "<worksheet><sheetData><row><c><v>42</v></c></row></sheetData></worksheet>",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, body in parts.items():
            z.writestr(name, body)
    return out.getvalue()


def _pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Author": STAFF_NAME, "/Creator": "Word for Ada", "/Title": "Lease review"})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _everything(data: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return b"".join(z.read(n) for n in z.namelist())


# ---------- cleaning the files ----------

def test_word_files_lose_every_staff_name_but_keep_their_content():
    cleaned, ok = strip_document_metadata(_docx(), ".docx")
    assert ok
    blob = _everything(cleaned)
    assert STAFF_NAME.encode() not in blob and b"Ada Legal" not in blob and b"ada@example.test" not in blob
    assert b"Clause 4 is fine." in blob and b"Lease review" in blob and b"Check this" in blob
    assert b'w:author="B &amp; A Essentials"' in blob and b'w:initials="BA"' in blob
    with zipfile.ZipFile(io.BytesIO(cleaned)) as z:
        assert "docProps/custom.xml" not in z.namelist()
        assert b"custom.xml" not in z.read("_rels/.rels") + z.read("[Content_Types].xml")


def test_excel_files_lose_staff_names_but_table_names_stay():
    cleaned, ok = strip_document_metadata(_xlsx(), ".xlsx")
    blob = _everything(cleaned)
    assert ok and STAFF_NAME.encode() not in blob and b"ada@example.test" not in blob
    assert b'displayName="Budget"' in blob  # a table name, used by formulas: unchanged
    assert b"<author>B &amp; A Essentials</author>" in blob and b"<v>42</v>" in blob


def test_pdf_files_lose_their_author_and_keep_their_pages():
    cleaned, ok = strip_document_metadata(_pdf(), ".pdf")
    reader = PdfReader(io.BytesIO(cleaned))
    assert ok and len(reader.pages) == 1
    assert not reader.metadata or "/Author" not in reader.metadata
    assert STAFF_NAME.encode() not in cleaned


def test_a_file_that_cant_be_cleaned_is_kept_and_reported():
    damaged = b"%PDF-1.4\n% not really a pdf\n"
    assert strip_document_metadata(damaged, ".pdf") == (damaged, False)
    assert strip_document_metadata(b"PK\x03\x04broken", ".docx") == (b"PK\x03\x04broken", False)
    assert strip_document_metadata(b"a,b\n", ".csv") == (b"a,b\n", True)


def test_staff_uploads_are_cleaned_and_client_uploads_are_left_alone(organization, owner, specialist):
    staff_file = store_upload(organization=organization, user=specialist, purpose=FilePurpose.DELIVERABLE,
                              uploaded_file=SimpleUploadedFile("review.docx", _docx()))
    assert staff_file.names_removed is True and staff_file.size_bytes == len(strip_document_metadata(_docx(), ".docx")[0])
    client_file = store_upload(organization=organization, user=owner,
                               uploaded_file=SimpleUploadedFile("mine.docx", _docx()))
    assert client_file.names_removed is None and client_file.size_bytes == len(_docx())


# ---------- what clients see ----------

def test_the_data_download_names_staff_as_the_team(client, organization, owner, ops_user, make_task):
    from apps.accounts import privacy

    ops_user.full_name = STAFF_NAME
    ops_user.save(update_fields=["full_name"])
    task = make_task(organization, owner)
    messaging.post_task_message(task=task, author=ops_user, body="We have started.")
    data = json.dumps(privacy.export_data(owner))
    assert STAFF_NAME not in data and "B & A team" in data and "We have started." in data


# ---------- what specialists see of clients ----------

def test_a_client_without_a_name_shows_as_client_never_their_email(organization, make_task, ops_user):
    nameless = make_user("hidden.client@example.test", full_name="")
    from apps.organizations.models import Membership, MembershipRole

    Membership.objects.create(organization=organization, user=nameless, role=MembershipRole.OWNER)
    task = make_task(organization, nameless)
    message = messaging.post_task_message(task=task, author=nameless, body="Any update?")
    assert message.author_name == "Client"
    page = login_client(ops_user).get(f"/staff/tasks/{task.pk}/").content.decode()
    assert "hidden.client@example.test" not in page and "Client" in page
