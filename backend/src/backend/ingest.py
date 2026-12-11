"""Uploads and extraction for every stored file, whether a run input or a reference document (AC-11).

The source goes to S3 first and the file's meta.json says `extracting`. Extraction then runs in the
background, and meta.json moves to `ready`, `partial` or `failed`; parsed.json appears beside it.
PDFs are split into one-page PDFs first, so every page keeps its locator (D9).
"""

import asyncio
import io
import re
import tempfile
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePath
from typing import IO

from pydantic import BaseModel, Field
from pypdf import PdfReader, PdfWriter

from agent.behavior_gap.schemas import FileLabel
from agent.common import FileType
from agent.five_whys.schemas import EvidenceType, PmrFileType
from agent.tools.doc_extraction import DocumentExtraction
from agent.tools.document_parse import ParseFailed, build_parsed_document
from agent.tools.registry import ResolvedComponent
from agent.tools.telemetry import span
from backend.store import Store

EXTENSIONS = {
    ".png": FileType.PNG,
    ".jpg": FileType.JPG,
    ".jpeg": FileType.JPG,
    ".pdf": FileType.PDF,
    ".pptx": FileType.PPTX,
    ".docx": FileType.DOCX,
    ".xlsx": FileType.XLSX,
}

CONTENT_TYPES = {
    FileType.PNG: "image/png",
    FileType.JPG: "image/jpeg",
    FileType.PDF: "application/pdf",
    FileType.PPTX: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    FileType.DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    FileType.XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class FileStatus(StrEnum):
    EXTRACTING = "extracting"
    READY = "ready"
    PARTIAL = "partial"
    FAILED = "failed"


class FileRecord(BaseModel):
    """A stored file's meta.json. Changes as extraction progresses; the source file never does."""

    file_id: str
    filename: str
    file_type: FileType
    size_bytes: int
    s3_uri: str
    uploaded_at: datetime
    uploaded_by: str
    status: FileStatus
    label: FileLabel | None = None  # SoG material for the Behavior Gap Agent
    evidence_type: EvidenceType | None = None  # PMR for the 5 Whys Agent (spec §6.2)
    study_id: str | None = None  # PMR
    slot: str | None = None  # reference documents
    version: str | None = None  # reference documents
    page_count: int | None = None
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    extracted_at: datetime | None = None


class UnsupportedFile(Exception):
    pass


def run_files(store: Store, run_id: str) -> list[FileRecord]:
    """A run's uploaded files, oldest first."""
    files_key = store.key("runs", run_id, "files")
    metas = [store.get_json(f"{files_key}/{file_id}/meta.json") for file_id in store.list_dirs(files_key)]
    return sorted((FileRecord.model_validate(m) for m in metas if m), key=lambda f: f.uploaded_at)


def file_type_for(filename: str) -> FileType:
    file_type = EXTENSIONS.get(PurePath(filename).suffix.lower())
    if file_type is None:
        supported = ", ".join(sorted(EXTENSIONS))
        raise UnsupportedFile(f"{filename}: unsupported file type (supported: {supported})")
    return file_type


def check_pmr_type(filename: str) -> None:
    """PMR must be DOCX, PDF or PPTX (spec §6.2)."""
    if file_type_for(filename).value not in {t.value for t in PmrFileType}:
        raise UnsupportedFile(f"{filename}: PMR files must be DOCX, PDF or PPTX (spec §6.2)")


def storage_name(filename: str) -> str:
    """A key-safe version of the uploaded name; the original is kept in meta.json for display."""
    name = PurePath(filename).name
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "upload"


class Ingest:
    def __init__(self, store: Store, extraction: DocumentExtraction, component: ResolvedComponent) -> None:
        self.store = store
        self.extraction = extraction
        self.component = component

    def save_upload(
        self, folder_key: str, file_id: str, filename: str, fileobj: IO[bytes], size_bytes: int, uploaded_by: str, **meta
    ) -> FileRecord:
        """Store the source and its meta.json (status `extracting`). Blocking; call from a thread."""
        file_type = file_type_for(filename)
        source_key = f"{folder_key}/source/{storage_name(filename)}"
        self.store.put_file(source_key, fileobj, CONTENT_TYPES[file_type])
        record = FileRecord(
            file_id=file_id,
            filename=PurePath(filename).name,
            file_type=file_type,
            size_bytes=size_bytes,
            s3_uri=self.store.uri(source_key),
            uploaded_at=datetime.now(UTC),
            uploaded_by=uploaded_by,
            status=FileStatus.EXTRACTING,
            **meta,
        )
        self.store.put_json(f"{folder_key}/meta.json", record)
        return record

    async def extract(self, folder_key: str, record: FileRecord) -> FileRecord:
        """Extract and parse a saved file, then record the outcome in its meta.json."""
        with span("extract_file", file_id=record.file_id, file_type=record.file_type):
            try:
                if record.file_type is FileType.PDF:
                    page_uris = await asyncio.to_thread(self._split_pdf, folder_key, record)
                    results = await asyncio.gather(
                        *(
                            self.extraction.extract(uri, job_id=f"psd-{record.file_id}-p{n:04d}")
                            for n, uri in enumerate(page_uris, start=1)
                        )
                    )
                else:
                    results = [await self.extraction.extract(record.s3_uri, job_id=f"psd-{record.file_id}")]
                doc = build_parsed_document(
                    record.file_id,
                    record.s3_uri,
                    record.file_type,
                    results,
                    component=self.component.record_name,
                    record_id=self.component.record_id,
                    record_version=self.component.record_version,
                )
                await asyncio.to_thread(self.store.put_json, f"{folder_key}/parsed.json", doc)
                outcome = {"status": FileStatus(doc.status), "page_count": len(doc.pages), "warnings": doc.warnings}
            except ParseFailed as exc:
                outcome = {"status": FileStatus.FAILED, "error": str(exc), "error_code": exc.error_code}
            except Exception as exc:  # anything else still has to reach the user as a failed file
                outcome = {"status": FileStatus.FAILED, "error": f"extraction failed: {exc}"}
        updated = record.model_copy(update=outcome | {"extracted_at": datetime.now(UTC)})
        await asyncio.to_thread(self.store.put_json, f"{folder_key}/meta.json", updated)
        return updated

    def _split_pdf(self, folder_key: str, record: FileRecord) -> list[str]:
        """Write each page as its own PDF next to the source; returns their S3 URIs in page order."""
        uris = []
        with tempfile.TemporaryFile() as source:
            self.store.download_to(self.store.key_of(record.s3_uri), source)
            source.seek(0)
            for n, page in enumerate(PdfReader(source).pages, start=1):
                writer = PdfWriter()
                writer.add_page(page)
                buffer = io.BytesIO()
                writer.write(buffer)
                key = f"{folder_key}/pages/{n:04d}.pdf"
                self.store.put_bytes(key, buffer.getvalue(), CONTENT_TYPES[FileType.PDF])
                uris.append(self.store.uri(key))
        if not uris:
            raise ParseFailed("the PDF has no pages")
        return uris
