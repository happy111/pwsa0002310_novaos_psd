"""The extraction stub (agent/src/agent/tools/doc_extraction_stub.py) stands in for the DRA 66 -> 65 hop.

These tests drive the real Ingest and document_parse through it, so they fail if the stub stops
answering the way the component does.
"""

import asyncio
import io
import json

import pytest

from agent.common import FileType
from agent.tools.doc_extraction_stub import STUB_COMPONENT, STUB_WARNING, StubDocumentExtraction
from agent.tools.document_parse import ParsedDocument
from backend.config import Settings
from backend.ingest import FileStatus, Ingest
from backend.store import Store

from agent.testing.fakes import FakeS3

SAMPLE = "Community cardiologists keep prescribing drug A.\nCoverage checks delay the newer class."


def ingest_for(s3: FakeS3, text: str | None = None) -> tuple[Ingest, Store]:
    store = Store(s3, "test-bucket", "psd-engine/test")
    return Ingest(store, StubDocumentExtraction(s3_client=s3, text=text), STUB_COMPONENT), store


def upload(ingest: Ingest, store: Store, filename: str, body: bytes) -> tuple[str, object]:
    folder = store.key("runs", "r1", "files", "f1")
    record = ingest.save_upload(folder, "f1", filename, io.BytesIO(body), len(body), "demo-insights")
    return folder, record


def parsed_of(s3: FakeS3, folder: str) -> ParsedDocument:
    return ParsedDocument.model_validate_json(s3.objects[f"{folder}/parsed.json"])


def test_check_tools_never_refuses_uploads() -> None:
    """The real client raises ExtractionUnavailable when the gateway is missing; the stub cannot."""
    asyncio.run(StubDocumentExtraction().check_tools())


def test_sample_text_reaches_parsed_json_with_a_warning() -> None:
    s3 = FakeS3()
    ingest, store = ingest_for(s3, text=SAMPLE)
    folder, record = upload(ingest, store, "notes.docx", b"not a real docx")

    updated = asyncio.run(ingest.extract(folder, record))

    doc = parsed_of(s3, folder)
    assert [p.text for p in doc.pages] == SAMPLE.split("\n")  # docx: one paragraph per line
    assert [p.locator for p in doc.pages] == ["para 1", "para 2"]
    # Stubbed text must never pass as real extraction.
    assert STUB_WARNING in doc.warnings
    assert doc.status == "partial"
    assert updated.status is FileStatus.PARTIAL
    assert doc.extraction.engines == ["stub"]
    assert doc.extraction.component == "document-processing-tools (stub)"


@pytest.mark.parametrize(
    ("filename", "locators"),
    [("deck.pptx", ["slide 1"]), ("sheet.xlsx", ["sheet Sheet1"]), ("map.png", ["image"])],
)
def test_section_markers_per_file_type(filename: str, locators: list[str]) -> None:
    """Agents cite by locator (FW-1), so the stub must emit the markers document_parse splits on."""
    s3 = FakeS3()
    ingest, store = ingest_for(s3, text="One line of sample text.")
    folder, record = upload(ingest, store, filename, b"stub bytes")

    asyncio.run(ingest.extract(folder, record))

    assert [p.locator for p in parsed_of(s3, folder).pages] == locators


def test_replay_of_recorded_results_is_off() -> None:
    """The replay path is commented out in _extract, so even a known test document gets stub text.

    When it is enabled, this test should assert the recorded result in
    agent/tests/fixtures/extraction/findings.docx.json is returned instead.
    """
    stub = StubDocumentExtraction(text=SAMPLE)

    result = asyncio.run(stub.extract("s3://b/psd-engine/x/source/findings.docx", job_id="j1"))

    assert result.result == {"extracted_text": SAMPLE, "tables": [], "metadata": {"engine": "stub"}}
    assert result.warnings == [STUB_WARNING]


def test_pdf_pages_use_the_pdf_s_own_text() -> None:
    """PDFs are split per page before extraction, so each call reads one page with pypdf."""
    pytest.importorskip("fpdf")
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", size=12)
    pdf.cell(0, 10, "Page one says coverage checks delay the newer class.")
    body = bytes(pdf.output())

    s3 = FakeS3()
    ingest, store = ingest_for(s3)
    folder, record = upload(ingest, store, "evidence.pdf", body)
    asyncio.run(ingest.extract(folder, record))

    doc = parsed_of(s3, folder)
    assert doc.file_type is FileType.PDF
    assert [p.locator for p in doc.pages] == ["page 1"]
    assert "coverage checks" in doc.pages[0].text
    assert any("read locally with pypdf" in w for w in doc.warnings)


def test_stub_never_reads_the_dra_65_result_bucket() -> None:
    """The result comes back inline (approach C), so the 5b fallback is never exercised."""
    s3 = FakeS3()
    stub = StubDocumentExtraction(s3_client=s3, text=SAMPLE)

    result = asyncio.run(stub.extract("s3://test-bucket/psd-engine/test/x/source/notes.docx", job_id="j1"))

    assert result.result_s3_uri is None
    assert result.result is not None


def test_mode_switch_defaults_to_the_real_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PSD_EXTRACTION_MODE", raising=False)
    assert Settings.from_env().extraction_mode == "gateway"
    monkeypatch.setenv("PSD_EXTRACTION_MODE", "stub")
    assert Settings.from_env().extraction_mode == "stub"
